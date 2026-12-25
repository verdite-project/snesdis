"""audit.py -- what does the running game use that the database does not know?

    python tools/emu/audit.py --inputs SCRIPT [--inputs SCRIPT ...] [--sram FILE.srm ...] [--rom ROM] [--frames N]
                              [--moved BUILD_DIR ...] [--banks] [--all] [--workers N] [--out DIR]
    python tools/emu/audit.py --list LIST [--ids ID,ID...|@FILE] [--states DIR] ...      the jobs of a list (jobcmp.py)

The static check of a moved ROM (docs/relocation.md) sees only the addresses the database knows. This
plays the ORIGINAL once, from power-on, follows every byte from the ROM through registers, work RAM,
stack, block moves and DMA, and lists what the database is missing:

    code        instructions that ran and are not code in the database, or are with other register widths
    pointers    words in data that were used as addresses of the ROM and are numbers in the database
    operands    the same for constants and operands of instructions
    wrong bank  words that are addresses in the database, but of another bank than the one they were used in
    no origin   addresses of the ROM made by arithmetic from which no address can be traced (for information,
                unless --moved says that the target moved)
    compared    numbers compared with an address the database knows (the end of a table, for example)
    shown       the other way round: addresses of the database that went to the video memory or to a register of the
                PPU, by a store, by DMA or by HDMA. That word is a number, and a moved ROM shows something else
    cut off     only with --moved: reads whose address the database knows and that reach another byte in that
                build, because something moved between the base and the byte, or the byte was taken for free space

with the line for db/ that would say so, where one follows. Each finding is an address a moved ROM gets
wrong when the thing it points at has moved. With --moved, the findings whose target did move in that build
are listed first: those are the faults to expect there. Exit status 0: nothing missing. It speaks for the
code this input ran and for nothing else. A job starts from a state: what work RAM held before it is of unknown
origin, so an address that was loaded by then is not reported. A missing `unit` (a table reached from its neighbour's address) shows
only with --moved, and only where that build moved the two apart: give it the padded and the rotated one.

On an SA-1 cartridge both processors are followed, and I-RAM and BW-RAM as well as work RAM; the addresses written to the
vector registers ($2203-2208, $220C-220F) and to its own DMA count as used.

`ramptr.tsv` in the output folder lists the work RAM that held addresses, for `wramptr.py decl --seen`.
`db/audit_ok.txt` holds findings that were looked at and need nothing: `<address> <reason>`, the address
of the ROM byte or of the instruction as printed.

The accounting is a small C program (native/origins.c); it is compiled once, with the compiler that
built the assembler, into the ext/ folder.
"""
import argparse
import collections
import concurrent.futures
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys

from snesdis import profile
from snesdis.cli import command
from snesdis.emu import ram
from snesdis.emu.env import M, P, ROM, ROOT

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.path.join(HERE, "native", "origins.c")
NONE = 0xFFFFFFFF
RAM = 0x1000000                                     # an instruction in work RAM

# the order is that of the enums in origins.c
OPERATIONS = ("", "LDA LDX LDY STA STX STY STZ ADC SBC AND ORA EOR CMP CPX CPY BIT INC DEC ASL LSR ROL ROR TSB TRB INX DEX INY DEY "
              "TAX TAY TXA TYA TXY TYX TCD TDC TCS TSC TXS TSX XBA PHA PHX PHY PHD PHB PHK PHP PLA PLX PLY PLD PLB PLP "
              "PEA PEI PER MVN MVP JMP JML JSR JSL RTS RTL RTI")
MODES = {"imp": 0, "acc": 1, "im": 2, "ix": 2, "i8": 2, "d": 3, "dx": 4, "dy": 5, "di": 6, "dxi": 7, "diy": 8, "dil": 9, "dily": 10,
         "sr": 11, "sry": 12, "a": 13, "ax": 14, "ay": 15, "al": 16, "alx": 17, "ai": 18, "axi": 19, "ail": 20, "r": 21, "rl": 21, "bm": 22}
USES = ("pointer in RAM", "index", "operand", "jump through it", "return to it", "DMA source", "HDMA table", "address in an HDMA table",
        "block move source", "compared", "bank", "equal to an address in a comparison", "wrong bank", "cut off from its base",
        "one end of a distance", "sent to the PPU")
RETURN, COMPARE, BANK, SAME, WRONG, APART, LESS, SHOWN = 4, 9, 10, 11, 12, 13, 14, 15
FORMAT = "[ByteCode,11] [P,2h] [SP,4h] [D,4h] [DB,2h] [A,4h] [X,4h] [Y,4h][EffectiveAddress,10][Align,60]"

Find = collections.namedtuple("Find", "use pc org hi bank by arith tmin tmax vmin first count")


# ------------------------------------------------------------------------------ the C program
def compiler():
    return shutil.which("gcc") or shutil.which("cc") or shutil.which("clang")


def program():
    """Path of the compiled origins.c; compiled when the source is new."""
    from snesdis import toolchain
    with open(SOURCE, "rb") as f:
        key = hashlib.sha256(f.read()).hexdigest()[:12]
    path = os.path.join(toolchain.EXT_ROOT, "origins", "origins-%s%s" % (key, toolchain.EXE))
    if not os.path.isfile(path):
        cc = compiler()
        if not cc:
            raise SystemExit("no C compiler (gcc / cc / clang) on PATH")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d" % (path, os.getpid())
        r = subprocess.run([cc, "-O2", "-o", tmp, SOURCE], capture_output=True, text=True)
        if r.returncode:
            raise SystemExit("compile failed: %s\n%s" % (SOURCE, r.stderr))
        os.replace(tmp, path)
    return path


def bank_shift():
    return 15 if M.mode == "lorom" else 16


def load_build(folder):
    """-> (the ROM of a moved build, as bytes: u32 new file offset for each byte of the original, NONE = left out)"""
    import array
    from snesdis.emu.wramptr import ShiftMap
    with open(os.path.join(folder, P.output("sfc")), "rb") as f:
        image = f.read()
    to = array.array("I", [NONE]) * M.size
    for a, e, n in ShiftMap(os.path.join(folder, "shift-map.tsv")).pieces:
        to[a:e] = array.array("I", range(n, n + e - a))
    return image, to.tobytes()


def write_config(path, rom, known, builds=()):
    """rom: the image; known: a byte per ROM byte, 0 = a number, 1 = part of an address the database knows,
    2 + n = part of the low 16 bits of an address in ROM bank n (file offset >> bank_shift()); builds: of load_build()."""
    from snesdis.c816 import OPS
    ops = OPERATIONS[1].split()
    pages = [M.rom_off(i << 13) for i in range(2048)]
    vec = [int.from_bytes(rom[i:i + 2], "little") for i in (M.rom_off(a) for a in (0xFFEA, 0xFFEE, 0xFFE4, 0xFFE6, 0xFFFA, 0xFFFE))]
    # the first is the NMI: it counts the frames. An address of 0 counts too: a handler can stand at the start of RAM
    with open(path, "wb") as f:
        f.write((b"ORG2" if M.mode == "sa1" else b"ORG1") + struct.pack("<I", len(rom)))
        f.write(struct.pack("<2048I", *[NONE if p is None else p for p in pages]))
        f.write(bytes(ops.index(mn) + 1 if mn in ops else 0 for mn, _ in OPS))
        f.write(bytes(MODES[mode] for _, mode in OPS))
        f.write(struct.pack("<I%dI" % len(vec), len(vec), *vec))
        f.write(struct.pack("<I", bank_shift()))
        if M.mode == "sa1":
            f.write(struct.pack("<I", M.sram_size))
        f.write(bytes(rom) + bytes(known))
        f.write(struct.pack("<I", len(builds)))
        for image, to in builds:
            f.write(struct.pack("<I", len(image)) + bytes(image) + to)


def read_result(path):
    """-> (header {name: number}, {file offset: (width bits, instruction before)}, [Find],
    {(offset in the RAM (ram.py), bank) that held an address})"""
    ran, finds, held = {}, [], set()
    with open(path, encoding="ascii") as f:
        t = f.readline().lstrip("#").split()
        head = dict(zip(t[::2], map(int, t[1::2])))
        for line in f:
            t = line.split()
            if t[0] == "X":
                ran[int(t[1], 16)] = (int(t[2]), int(t[3], 16))
            elif t[0] == "P":
                held.add((int(t[1], 16), M.canon(int(t[2], 16) << bank_shift()) >> 16))
            else:
                v = [int(x, 16) for x in t[1:]]
                v[0], v[6], v[10], v[11] = int(t[1]), int(t[7]), int(t[11]), int(t[12])
                by = M.rom_off(v[5])                # an address as it ran, like pc
                v[5] = by if by is not None else v[5] | RAM
                if v[0] in (COMPARE, SAME, LESS):
                    v[7], v[8] = (M.canon(t & 0xFFFFFF) if t & RAM else t for t in v[7:9])
                finds.append(on_rom(Find(*v)))
    return head, ran, finds, held


def merge(results):
    head, ran, finds, held = collections.Counter(), {}, {}, set()
    for h, r, fs, p in results:
        head.update(h)
        held |= p
        for o, (bits, frm) in r.items():
            ran[o] = (ran[o][0] | bits, ran[o][1]) if o in ran else (bits, frm)
        for f in fs:
            k = (f.use, f.pc, f.org)
            g = finds.get(k)
            finds[k] = f if g is None else g._replace(arith=f.arith | g.arith, tmin=min(f.tmin, g.tmin), tmax=max(f.tmax, g.tmax),
                                                      vmin=min(f.vmin, g.vmin), count=f.count + g.count)
    return head, ran, sorted(finds.values()), held


# -------------------------------------------------------------------------------- one run
class _Pipe:
    """What jobs.run_job begins when the start state is loaded, and ends behind the last frame."""
    def __init__(self, pipe):
        self.pipe = pipe

    def begin(self, m, _emulation):
        m.trace_both(FORMAT, "[P,2h] [SP,4h]")
        m.dll.StartLogTraceToFile(self.pipe.encode("ascii"))
        m._trace_on = True

    def end(self, m):
        m.trace_stop()


def record(rom, inputs, frames, config, out, sram=None):
    """Play the ROM with the trace going into the C program. inputs: a script (.inp), or a file with one job (.json)."""
    from snesdis.emu import inputs as inp
    from snesdis.emu import jobs, mesen
    pipe = r"\\.\pipe\%saudit_%d" % (P.name, os.getpid())
    p = subprocess.Popen([program(), config, out, pipe], stdout=subprocess.PIPE, text=True)
    m = None
    try:
        if p.stdout.readline().strip() != "ready":
            raise SystemExit("origins did not start")
        trace = _Pipe(pipe)
        if inputs.endswith(".json"):
            with open(inputs, encoding="utf-8") as f:
                job = json.load(f)
            jobs.use_rom(rom)
            m = mesen.Mesen(out + ".home")
            m.set_port2(job.get("port2", "none"))
            m.load(rom)
            jobs.run_job(m, dict(job, frames=min(frames or job["frames"], job["frames"])), tracer=trace)
            if p.wait(600):
                raise SystemExit("origins failed")
            return
        src = inp.InputSource.from_file(inputs)
        frames = frames or src.total_frames()
        ctx = type("Ctx", (), {})()
        m = mesen.Mesen(out + ".home")
        m.load(rom, sram=sram)
        ctx.m, ctx.frame, ctx.rom = m, 0, rom
        m.set_input(inp.mask_to_names(src.next(ctx)[0] or 0))

        def on_frame(m_, _f):
            ctx.frame += 1
            m.set_input(inp.mask_to_names(src.next(ctx)[0] or 0))
        trace.begin(m, 0)
        m.run(on_frame, frames)
        trace.end(m)
        if p.wait(600):
            raise SystemExit("origins failed")
    finally:
        if m is not None:
            m.close()
        if p.poll() is None:
            p.kill()                                # our own child
        shutil.rmtree(out + ".home", ignore_errors=True)


def job_files(lists, ids, states, out):
    """One file for each wanted job, its start state taken from the folder `states` when there is one: the folder with the files, or the one
    above it that jobcmp.py takes, which has them in `base`."""
    from snesdis.emu import jobcmp
    todo = [j for f in lists for j in jobcmp.load_list(f)]
    if ids:
        want = jobcmp.want_ids(ids)
        lost = want - {j["id"] for j in todo}
        if lost:
            raise SystemExit("in no list (--list): %s" % ", ".join(sorted(lost)))
        todo = [j for j in todo if j["id"] in want]
    files = []
    for n, j in enumerate(todo):
        if states and j.get("state") and not j.get("sram"):
            name = os.path.basename(j["state"])
            place = os.path.join(states, name)
            if not os.path.exists(place) and os.path.exists(os.path.join(states, "base", name)):
                place = os.path.join(states, "base", name)
            j = dict(j, state=os.path.abspath(place))
        files.append(os.path.join(out, "job%d.json" % n))
        with open(files[-1], "w", encoding="utf-8", newline="\n") as f:
            json.dump(j, f)
    return files


# ----------------------------------------------------------------------------- the database
class Known:
    """What the database says: address bytes, code, labels."""

    def __init__(self):
        from snesdis import db as dbmod
        from snesdis.build import overlays, shiftcheck
        from snesdis.model import analysis
        from snesdis.source import gen
        from snesdis.trace import run as tracemod
        database = dbmod.DB()
        self.prog = prog = analysis.Program(tracemod.load_image(database), database)
        g = gen.Generator(prog, None)
        g.generate()
        self.bytes = bytearray(M.size)
        words = collections.defaultdict(set)        # overlay start -> the low words of the addresses its source holds
        packed = overlays.of(prog) if database.overlays else []
        for f in shiftcheck.symbolic_fields(prog, g)[0]:
            if f.kind not in (shiftcheck.CONST, "number"):
                if f.off >= M.size:
                    if f.n >= 2 and f.part == "addr" and f.target is not None and f.target < M.size:
                        words[next(v.vo for v in packed if v.vo <= f.off < v.off_end)].add(M.canon(f.target) & 0xFFFF)
                    continue
                known = 1
                if f.n >= 2 and f.part == "addr" and f.target is not None and f.target < M.size:
                    known = 2 + (f.target >> bank_shift())
                for i in range(f.off, min(f.off + f.n, M.size)):
                    self.bytes[i] = known if i < f.off + 2 else 1
        self.start = {}                             # instruction start -> (m, x)
        self.code = bytearray(M.size)
        for o, ins in prog.insn.items():
            if o < M.size:
                self.start[o] = (ins.m, ins.x)
                for i in range(o, min(o + ins.ln, M.size)):
                    self.code[i] = 1
        self.fixed = [(r.off, r.offend) for r in prog.regions if getattr(r, "fixed", False)]
        rom = profile.current().read_rom() if packed else b""
        self.packed = [(at, at + v.packing.unpack(rom, at)[1], words[v.vo], v.what) for v in packed for at in v.places]

    def place(self, off):
        """'name+$n' of the routine or data an offset lies in."""
        if off & RAM:
            return ""
        i = self._before(off)
        return "" if i is None else "%s+$%X" % (self.prog.labels[i].text, off - i) if off - i else self.prog.labels[i].text

    def _before(self, off):
        import bisect
        if not hasattr(self, "_lab"):
            self._lab = sorted(o for o in self.prog.labels if o < M.size)
        i = bisect.bisect_right(self._lab, off) - 1
        return self._lab[i] if i >= 0 else None


def accepted():
    path = os.path.join(ROOT, "db", "audit_ok.txt")
    out = {}
    if os.path.isfile(path):
        from snesdis.c816 import parse_addr
        with open(path, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                t = line.split("#")[0].split(None, 1)
                if t:
                    if len(t) < 2:
                        raise SystemExit("db/audit_ok.txt:%d: give a reason" % n)
                    out[M.rom_off(parse_addr(t[0]))] = t[1].strip()
    return out


# -------------------------------------------------------------------------------- the report
def fa(a):
    return "%02X:%04X" % (a >> 16, a & 0xFFFF)


def at(off):
    return "RAM %s" % fa(off & 0xFFFFFF) if off & RAM else fa(M.canon(off))


def rows_of(offs):
    """Offsets -> [(start, stride, count)]: runs of the same step, for one line instead of a hundred."""
    offs = sorted(set(offs))
    out, i = [], 0
    while i < len(offs):
        j = i + 1
        step = offs[j] - offs[i] if j < len(offs) else 0
        while j + 1 < len(offs) and offs[j + 1] - offs[j] == step:
            j += 1
        if j < len(offs) and (j - i >= 2 or step == 2):
            out.append((offs[i], step, j - i + 1))
            i = j + 1
        else:
            out.append((offs[i], 0, 1))
            i += 1
    return out


def base_of(f, rom):
    """Is the word in the ROM the address (or the base something small was added to)? The other finds are
    offsets and indexes that arithmetic has turned into an address of the ROM."""
    if f.hi == NONE:
        return False
    word = rom[f.org] | rom[f.hi] << 8
    if f.use == RETURN:                                             # nothing is added to an address a return takes
        return f.vmin - word in (0, 1)
    return word == f.vmin and (word >= 0x100 or not f.arith) or word >= 0x100 and 0 <= f.vmin - word < 0x1000


def on_rom(f):
    """A byte the CPU made (half of a return address) is no place in the ROM: the find without it."""
    return f._replace(**{k: NONE for k in ("org", "hi", "bank") if getattr(f, k) >= 0x80000000})


def in_packed(f, packed):
    """The packed program (Known.packed) whose bytes the word of a find is read from, or None. The build packs what the linker made of its source, so
    a word that the source has as an address follows, and one it has not is missing there, not in a `ptrfield` line for the packed bytes."""
    return next((v for v in packed if f.org != NONE and v[0] <= f.org < v[1]), None)


def one_less(f, rom):
    """Does the word hold the address of the byte before the code, as RTS and RTL take it?"""
    return f.use == RETURN and f.hi != NONE and (rom[f.org] | rom[f.hi] << 8) + 1 & 0xFFFF == f.tmin & 0xFFFF


def group(finds, rom, moved=()):
    """Data findings that belong together: read by the same instruction, target in the same bank -> list of dicts."""
    out = collections.OrderedDict()
    for f in finds:
        g = out.setdefault((f.by, f.tmin >> 16), {"by": f.by, "bank": f.tmin >> 16, "words": {}, "users": collections.Counter(), "uses": set(),
                                                    "split": False, "less": False, "far": False, "moved": 0, "first": f.first, "tmin": f.tmin, "tmax": f.tmax})
        word = rom[f.org] | rom[f.hi] << 8 if f.hi != NONE else None
        exact = word == f.vmin
        g["words"][f.org] = g["words"].get(f.org, False) or exact  # some use took the word as it is
        g["users"][f.pc] += f.count
        g["uses"].add(f.use)
        g["split"] |= f.hi != f.org + 1
        g["less"] |= one_less(f, rom)
        g["far"] |= f.bank != NONE and f.bank == f.org + 2
        g["moved"] |= any(mv(f.tmin) or mv(f.tmax) for mv in moved)
        g["first"] = min(g["first"], f.first)
        g["tmin"], g["tmax"] = min(g["tmin"], f.tmin), max(g["tmax"], f.tmax)
    return sorted(out.values(), key=lambda g: (-bool(g["moved"]), g["first"]))


def proposal(g):
    """Lines for db/seeds.txt that say what the group of data findings shows."""
    if g["split"]:
        return []
    if g["less"]:                                   # with the widths the code runs with
        return ["codetable %s-%s m16 x16 bank=%02X minus1" % (fa(M.canon(o)), fa(M.canon(o) + (n - 1) * (st or 2) + 2), g["bank"])
                for o, st, n in rows_of(g["words"]) if st in (0, 2)]
    kind = "ptr24" if g["far"] else "ptr16 bank=%02X" % g["bank"]
    return ["ptrfield %s %s%s" % (fa(M.canon(o)), kind, " stride=%d count=%d" % (st, n) if n > 1 else "") for o, st, n in rows_of(g["words"])]


def shown_rows(finds, known, rom):
    """The findings "sent to the PPU" -> a list of paragraphs, one for a constant in code or a run of data bytes."""
    places = collections.OrderedDict()
    for f in sorted(finds, key=lambda f: f.org):
        o = f.org
        if known.code[o]:
            while o > 0 and o not in known.start and f.org - o < 4:
                o -= 1
        elif places:
            last = next(reversed(places))
            if not known.code[last] and f.org - places[last][-1].org <= 1:
                o = last
        places.setdefault(o, []).append(f)
    out = []
    for o, fs in places.items():
        r = ["  %s%s  %s  %d byte(s)%s to $%04X by %s, first in frame ~%d" % (
            fa(M.canon(o)), "" if known.code[o] or fs[-1].org == o else "-" + fa(M.canon(fs[-1].org)), known.place(o), len({f.org for f in fs}),
            "" if fs[0].vmin == NONE else " by way of %s" % fa(fs[0].vmin), fs[0].tmin, ", ".join(sorted({at(f.pc) for f in fs})[:4]), min(f.first for f in fs))]
        ins = known.prog.insn.get(o) if known.code[o] else None
        if ins is not None and ins.ln == 3:
            r.append("      in operands.txt: %s $%04X" % (fa(M.canon(o)), rom[o + 1] | rom[o + 2] << 8))
        out.append(r)
    return out


def moved_by(folder):
    """-> a function: did this address of the original move in that build?"""
    from snesdis.emu.wramptr import ShiftMap
    pieces = [(a, e) for a, e, n in ShiftMap(os.path.join(folder, "shift-map.tsv")).pieces if a != n]

    def f(addr):
        o = M.rom_off(addr)
        return o is not None and any(a <= o < e for a, e in pieces)
    return f


def report(head, ran, finds, known, rom, moved=(), banks=False, everything=False, ok={}, seeds=None):
    """-> (lines, number of findings); seeds: a list that gets every proposed line for db/seeds.txt"""
    lines, total, limit = [], 0, 10 ** 9 if everything else 40
    code = known.code

    def section(title, rows, note="", limit=limit, counted=None):
        nonlocal total
        total += len(rows) if counted is None else counted
        lines.append("\n== %s: %d ==" % (title, len(rows)))
        if rows and note:
            lines.append("   " + note)
        for r in rows[:limit]:
            lines.extend(r)
        if len(rows) > limit:
            lines.append("   ... %d more (--all)" % (len(rows) - limit))

    widths = ("m16 x16", "m16 x8", "m8 x16", "m8 x8")
    rows, last = [], None
    for o in sorted(ran):
        bits, frm = ran[o]
        if o in known.start or o in ok:
            continue
        if last is not None and o - last <= 4 and not code[o - 1]:
            last = o
            continue
        last = o
        w = [widths[i] for i in range(4) if bits >> i & 1]
        src = M.rom_off(frm) if frm != NONE else None
        rows.append(["  %s  %s  %s  from %s %s" % (fa(M.canon(o)), " or ".join(w), "inside another instruction" if code[o] else "not code",
                                                      at(src) if src is not None else "RAM %s" % fa(frm), known.place(src) if src is not None else "")])
    section("code that ran and is not in the code map", rows, "look at the instruction it came from: a tablelen, hook, immslot or seed is missing")
    rows = []
    for o in sorted(ran):
        if o in known.start and o not in ok:
            m, x = known.start[o]
            w = [widths[i] for i in range(4) if ran[o][0] >> i & 1]
            from snesdis.c816 import oplen
            other = [i for i in range(4) if ran[o][0] >> i & 1 and oplen(rom[o], i >> 1, i & 1) != oplen(rom[o], m, x)]
            if other:
                rows.append(["  %s  ran with %s, the map has %s  (%s)" % (fa(M.canon(o)), " or ".join(w), widths[m << 1 | x], known.place(o))])
    section("instructions of another length than in the code map", rows)

    def is_operand(f):
        return bool(code[f.org])

    finds = [f for f in finds if f.pc not in ok and f.org not in ok and f.by not in ok]
    wrong = [f for f in finds if f.use == WRONG]
    apart = [f for f in finds if f.use == APART]
    shown = [f for f in finds if f.use == SHOWN]
    finds = [f for f in finds if f.use not in (WRONG, APART, SHOWN)]
    lost = [f for f in finds if f.use not in (BANK, COMPARE) and (f.org == NONE or not base_of(f, rom))]
    finds = [f for f in finds if f.use in (BANK, COMPARE) or f.org != NONE and base_of(f, rom)]
    data = [f for f in finds if f.org != NONE and f.use not in (BANK, COMPARE) and not is_operand(f)]
    text, inside = [], collections.OrderedDict()
    for f in data:
        v = in_packed(f, known.packed)
        word = rom[f.org] | rom[f.hi] << 8 if f.hi != NONE else None
        if v is not None and word not in v[2]:
            inside.setdefault((v[0], word), (v, []))[1].append(f)
    for (_start, word), (v, fs) in inside.items():
        text.append(["  %s: $%04X at %s is used as %s, first in frame ~%d, by %s" % (
            v[3], word, at(fs[0].org), fa(fs[0].tmin), min(f.first for f in fs), ", ".join(sorted({at(f.pc) for f in fs})[:4]))])
    section("words in packed programs used as addresses", text, "the source of the program (`overlay`) has them as numbers: a line for its unpacked address")
    data = [f for f in data if in_packed(f, known.packed) is None]
    text = []
    for g in group(data, rom, moved):
        lo, hi, n = min(g["words"]), max(g["words"]), len(g["words"])
        odd = n - sum(g["words"].values())
        users = [pc for pc, _ in g["users"].most_common()]
        r = ["  %s%s%s  %d word(s), read by %s %s" % ("MOVED  " if g["moved"] else "", fa(M.canon(lo)), "" if n == 1 else "-" + fa(M.canon(hi)), n,
                                                        at(g["by"]), known.place(g["by"])),
             "      %s; to %s%s, first in frame ~%d%s%s; used by %s%s" % (
                 " / ".join(USES[u] for u in sorted(g["uses"])), fa(g["tmin"]), "" if g["tmin"] == g["tmax"] else "-" + fa(g["tmax"]), g["first"],
                 "; %d only with something added" % odd if odd else "", "; halves apart" if g["split"] else "",
                 ", ".join(at(u) for u in users[:4]), " and %d more" % (len(users) - 4) if len(users) > 4 else "")]
        p = proposal(g)
        if seeds is not None and p:
            seeds.append("# read by %s, target %s-%s" % (at(g["by"]), fa(g["tmin"]), fa(g["tmax"])))
            seeds.extend(p)
        r += ["      " + s for s in (p if everything else p[:4])]
        if len(p) > 4 and not everything:
            r.append("      ... %d more lines (--all)" % (len(p) - 4))
        text.append(r)
    section("words in data used as addresses", text, "the lines below are for db/seeds.txt; a table is usually longer than what was read")

    text, seen = [], collections.OrderedDict()
    for f in finds:
        if f.org != NONE and f.use not in (BANK, COMPARE) and is_operand(f):
            seen.setdefault(f.org, []).append(f)
    order = sorted(seen.values(), key=lambda fs: (not any(mv(f.tmin) or mv(f.tmax) for mv in moved for f in fs), fs[0].org))
    for fs in order:
        f = fs[0]
        site = f.org
        while site > 0 and site not in known.start and f.org - site < 4:
            site -= 1
        mvd = any(mv(q.tmin) or mv(q.tmax) for mv in moved for q in fs)
        r = ["  %s%s  %s  %s, to %s%s; used by %s" % (
            "MOVED  " if mvd else "", fa(M.canon(site)), known.place(site), USES[f.use], fa(min(q.tmin for q in fs)),
            "" if len(fs) == 1 and f.tmin == f.tmax else "-" + fa(max(q.tmax for q in fs)), ", ".join(sorted({at(q.pc) for q in fs})[:4]))]
        ins = known.prog.insn.get(site)
        if ins is not None and ins.ln == 3 and f.hi == f.org + 1:
            r.append("      ptrimm %s bank=%02X%s" % (fa(M.canon(site)), f.tmin >> 16, " minus1" if any(one_less(q, rom) for q in fs) else ""))
            if seeds is not None:
                seeds.append(r[-1].strip())
        text.append(r)
    section("constants and operands used as addresses", text)

    text = []
    for g in group(wrong, rom, moved):
        text.append(["  %s%s%s  %d word(s), read by %s %s, used in bank %02X by %s" % (
            "MOVED  " if g["moved"] else "", fa(M.canon(min(g["words"]))), "" if len(g["words"]) == 1 else "-" + fa(M.canon(max(g["words"]))), len(g["words"]),
            at(g["by"]), known.place(g["by"]), g["bank"], ", ".join(at(u) for u in list(g["users"])[:4]))])
    section("addresses the database has in another bank", text,
            "a pointer table that is too long (`python tools/show.py` on it), or a wrong bank= or DB=; the line in db/ has to change")
    section("addresses in the database that are sent to the PPU", shown_rows(shown, known, rom),
            "numbers, by their use: a moved ROM shows something else. A pointer table that is too long, or a constant taken for an address;\n   "
            "a transfer that also sends work RAM nobody looks at is harmless (db/audit_ok.txt)")
    text, sites = [], collections.OrderedDict()
    for f in sorted(apart, key=lambda f: f.first):
        sites.setdefault(f.pc, []).append(f)
    for pc, fs in sites.items():
        lo, hi, base = min(f.tmin for f in fs), max(f.tmax for f in fs), min(f.vmin for f in fs)
        text.append(["  MOVED  %s  %s  base $%04X%s, reaches %s%s, first in frame ~%d" % (
            at(pc), known.place(pc), base, "" if len(fs) == 1 else " and %d more" % (len(fs) - 1), fa(lo), "" if lo == hi else "-" + fa(hi), fs[0].first)])
    section("reads that reach another byte in the moved build", text, "the base moved and the byte did not, or not as far, or it was left out as free space: "
            "`unit <from the base to the end of the table>`")
    text, risky = [], 0
    sites = collections.OrderedDict()
    for f in sorted(lost, key=lambda f: f.pc):
        sites.setdefault((f.pc, f.use), []).append(f)
    for (pc, use), fs in sorted(sites.items(), key=lambda kv: not any(mv(f.tmin) or mv(f.tmax) for mv in moved for f in kv[1])):
        risky += any(mv(f.tmin) or mv(f.tmax) for mv in moved for f in fs)
        lo, hi, src = min(f.tmin for f in fs), max(f.tmax for f in fs), [f.org for f in fs if f.org != NONE]
        text.append(["  %s%s  %s  %s, to %s%s%s" % (
            "MOVED  " if any(mv(f.tmin) or mv(f.tmax) for mv in moved for f in fs) else "", at(pc), known.place(pc), USES[use], fa(lo),
            "" if lo == hi else "-" + fa(hi), "" if not src else ", from %d number(s), the first at %s" % (len(src), at(min(src))))])
    section("addresses with no origin", text, "computed, or carried by a way that is not followed. Not counted unless the target has moved: "
            "whole blocks of graphics or records\n   are often addressed by number * size, and that is right while the block stays where it is, in one piece",
            max(risky, 10) if not everything else limit, risky)

    text = ["  %s  %s  with $%04X" % (at(f.pc), known.place(f.pc), f.vmin) for f in finds if f.use == COMPARE]
    section("numbers compared with an address", [[t] for t in text], "if it is the end of a table, give it a label (ptrimm)")

    bank = [f for f in finds if f.use == BANK]
    if banks:
        section("bank bytes that are numbers (they matter for --move only)", [
            ["  %s  bank $%02X, used by %s %s" % (at(f.org), f.vmin, at(f.pc), known.place(f.pc))] for f in bank])
    else:
        lines.append("\n%d bank byte(s) are numbers: they matter for --move only (--banks lists them)" % len({f.org for f in bank}))
    return lines, total


def batteries(inputs, srams):
    """The battery file of each input script: none, the same for all, or one for each in their order (`-`: none)."""
    if len(srams) not in (0, 1, len(inputs)):
        raise SystemExit("error: %d --sram for %d --inputs: give none, one for all, or one for each (- for none)" % (len(srams), len(inputs)))
    each = srams if len(srams) == len(inputs) else (srams or ["-"]) * len(inputs)
    for f in each:
        if f != "-" and not os.path.isfile(f):
            raise SystemExit("error: no battery file %s" % f)
    return [None if f == "-" else os.path.abspath(f) for f in each]


def record_all(plays, todo, workers):
    """Run the commands, `workers` at a time; the next one starts as soon as one ends. The scripts whose run failed are named."""
    with concurrent.futures.ThreadPoolExecutor(max(1, workers)) as pool:
        codes = list(pool.map(subprocess.call, todo))
    if any(codes):
        raise SystemExit("error: %d of %d run(s) failed: %s" % (sum(map(bool, codes)), len(codes), " ".join(p for p, c in zip(plays, codes) if c)))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["record"]:
        record(argv[1], argv[2], int(argv[3]), argv[4], argv[5], *argv[6:7])
        return 0
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inputs", action="append", default=[])
    ap.add_argument("--list", action="append", default=[], help="job list; repeatable")
    ap.add_argument("--ids", help="only these jobs of the lists (comma-separated, or @FILE)")
    ap.add_argument("--states", metavar="DIR", help="folder with the start states of the original, or the one jobcmp.py takes, with a folder `base` in it (default: as the jobs name them)")
    ap.add_argument("--sram", action="append", default=[], metavar="FILE.srm",
                    help="battery RAM to start with: once for all inputs, or once for each in their order (- for none)")
    ap.add_argument("--rom", default=ROM, help="the original (default: the profile's ROM)")
    ap.add_argument("--frames", type=int, default=0, help="default: the length of the script")
    ap.add_argument("--moved", action="append", default=[], metavar="BUILD_DIR", help="a build of tools/build.py --shift: list first what moved there")
    ap.add_argument("--banks", action="store_true", help="also list bank bytes")
    ap.add_argument("--all", action="store_true", help="no limits on the length of the lists")
    ap.add_argument("--seeds", metavar="FILE", help="also write all proposed lines there, to be read and copied to db/seeds.txt")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--out", default=os.path.join(ROOT, "build", "emu", "audit"))
    a = ap.parse_args(argv)
    if not a.inputs and not a.list:
        ap.error("--inputs or --list")
    srams = batteries(a.inputs, a.sram)
    os.makedirs(a.out, exist_ok=True)
    plays = a.inputs + job_files(a.list, a.ids, a.states, a.out)
    srams += [None] * (len(plays) - len(a.inputs))
    with open(a.rom, "rb") as f:
        rom = f.read()
    if rom != P.read_rom():
        raise SystemExit("%s is not the original: the database describes that one only" % a.rom)
    known = Known()
    program()
    config = os.path.join(a.out, "config.bin")
    write_config(config, rom, known.bytes, [load_build(d) for d in a.moved])
    outs = [os.path.join(a.out, "%d.tsv" % i) for i in range(len(plays))]
    todo = [command("emu audit", "record", os.path.abspath(a.rom), os.path.abspath(s), str(a.frames), config, o, *([b] if b else [])) for s, o, b in zip(plays, outs, srams)]
    record_all(plays, todo, a.workers)
    head, ran, finds, held = merge([read_result(o) for o in outs])
    seeds = []
    lines, n = report(head, ran, finds, known, rom, [moved_by(d) for d in a.moved], a.banks, a.all, accepted(), seeds)
    if a.seeds:
        with open(a.seeds, "w", encoding="utf-8", newline="\n") as f:
            f.write("# proposed by emu audit: what a run used. Read them; a table is usually longer than what was read.\n")
            f.writelines(s + "\n" for s in seeds)
    with open(os.path.join(a.out, "ramptr.tsv"), "w", encoding="utf-8", newline="\n") as f:
        f.write("# work RAM that held an address of this bank (`wramptr.py decl --seen`)\n")
        f.writelines("%s\t%02X\n" % (ram.show(o), b) for o, b in sorted(held))
    print("%d instructions followed in %d run(s), %d places in the ROM; loads from work RAM that did not agree: %d of %d" % (
        head["rows"], len(outs), len(ran), head["mismatch"], head["loads"]))
    if head["full"]:
        print("WARNING: the list of findings overflowed; fix what is listed and run it again")
    print("\n".join(lines))
    print("\n%s" % ("AUDIT: %d finding(s)" % n if n else "AUDIT OK: this input used nothing the database does not know"))
    return 1 if n else 0


if __name__ == "__main__":
    sys.exit(main())
