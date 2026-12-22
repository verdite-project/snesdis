"""diverge.py -- the first instruction at which a moved ROM leaves the path of the original.

    python tools/emu/diverge.py --a ORIGINAL --b MOVED --inputs SCRIPT --frame N [--frames K] [--context 12]

compare.py names the frame in which two ROMs first differ. This plays both up to K frames before frame
N (default 5), logs every instruction of those K frames, turns the addresses of B back into those of
A with the shift map beside B (shift-map.tsv, written by tools/build.py --shift), and prints the
instructions around the first one that is not the same place in both. When the two are apart already at
the start of the log, or the processor of B has stopped, it looks for the place earlier. What to look for is a little
before it: a value in A, X or Y that is an address of the original in both ROMs, a pointer read from
a table nobody typed, a pushed return address.

The two streams can also part for a harmless reason: an interrupt that comes one instruction earlier or later,
because moved code takes another number of cycles.  When the difference is the start of an interrupt handler,
the streams are lined up again behind the handler and the search goes on (the line "interrupt moved").
The same holds for a loop that waits (it stores nothing and comes round with the same A, X and Y) and that one ROM
leaves some rounds later than the other ("wait loop"). And for a pointer that is stepped byte by byte,
`inc lo / bne + / inc hi`: the upper byte is stepped where the low byte wraps, which is another place of the
data when the data moved ("pointer carry"). Only INC or DEC of the cell right above the one that was just stepped
counts; the cells are printed, so that you can see that they are a pointer into moved data. These steps take
time: when nothing but them and what follows from them is left, the difference is timing. `--strict` passes over
nothing. How to tell a fault from timing: docs/relocation.md.
"""
import argparse
import bisect
import collections
import os
import re
import subprocess
import sys

from snesdis.cli import command
from snesdis.emu.env import M, ROOT, claim

FORMAT = "[PC,6h] [ByteCode,11h] [Disassembly][Align,48] A:[A,4h] X:[X,4h] Y:[Y,4h] S:[SP,4h] D:[D,4h] DB:[DB,2h] P:[P,8]"


def record(rom, inputs, start, frames, out):
    from snesdis.emu import inputs as inp
    from snesdis.emu import mesen
    src = inp.InputSource.from_file(inputs)
    ctx = type("Ctx", (), {})()
    m = mesen.Mesen(out + ".home")
    m.load(rom)
    ctx.m, ctx.frame, ctx.rom = m, 0, rom
    m.set_input(inp.mask_to_names(src.next(ctx)[0] or 0))

    def on_frame(m_, _f):
        ctx.frame += 1
        m.set_input(inp.mask_to_names(src.next(ctx)[0] or 0))
    if start:
        m.run(on_frame, start)
    m.trace_options(FORMAT)
    m.trace_start(out)
    m.run(on_frame, frames)
    m.trace_stop()
    m.close()


class Back:
    """Addresses of a moved ROM -> file offsets of the original."""

    def __init__(self, rom):
        from snesdis.emu.wramptr import ShiftMap
        path = os.path.join(os.path.dirname(os.path.abspath(rom)), "shift-map.tsv")
        if not os.path.isfile(path):
            raise SystemExit("no shift-map.tsv beside %s: B has to be a build of tools/build.py --shift" % rom)
        self.pieces = sorted((n, n + e - a, a) for a, e, n in ShiftMap(path).pieces)
        self.starts = [p[0] for p in self.pieces]

    def __call__(self, off):
        i = bisect.bisect_right(self.starts, off) - 1
        if i >= 0 and off < self.pieces[i][1]:
            return self.pieces[i][2] + off - self.pieces[i][0]
        return -1 - off


def places(path, back=None):
    """The program counter of every line: a file offset of the original, or the RAM address + 1<<24."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            a = int(line[:6], 16)
            o = M.rom_off(a)
            out.append(a | 1 << 24 if o is None else back(o) if back else o)
    return out


def handlers(rom):
    """File offsets the interrupt vectors of the original point at, and RAM addresses."""
    with open(rom, "rb") as f:
        data = f.read()
    out = set()
    for a in (0xFFEA, 0xFFEE):
        o = M.rom_off(a)
        v = data[o] | data[o + 1] << 8
        t = M.rom_off(v)
        out.add(v | 1 << 24 if t is None else t)
    return out


def first(a, b, entries, lines_a, lines_b, strict=False, passed=None):
    """-> (index in a, index in b, [interrupts, wait loops, {pointer carry steps: times}] that were passed over), or None
    when one stream ends first."""
    i = j = 0
    passed = [0, 0, collections.Counter()] if passed is None else passed
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            i, j = i + 1, j + 1
            continue
        if strict:
            return i, j, passed
        if a[i] in entries:
            n = behind(a, i, b[j], lines_a)
            if n:
                i = n
                passed[0] += 1
                continue
        if b[j] in entries:
            n = behind(b, j, a[i], lines_b)
            if n:
                j = n
                passed[0] += 1
                continue
        if i and j and a[i - 1] == b[j - 1]:
            n = carried(a, i, b[j], lines_a)
            if n:
                passed[2][_op(lines_a(i)).split("  ")[0].split(" A:")[0].strip() + " at " + lines_a(i)[:6]] += 1
                i = n
                continue
            n = carried(b, j, a[i], lines_b)
            if n:
                passed[2][_op(lines_b(j)).split("  ")[0].split(" A:")[0].strip() + " at " + lines_b(j)[:6] + " of B"] += 1
                j = n
                continue
        n = waited(a, i, b[j], entries, lines_a, _axy(lines_b(j)))
        if n:
            i = n
            passed[1] += 1
            continue
        n = waited(b, j, a[i], entries, lines_b, _axy(lines_a(i)))
        if n:
            j = n
            passed[1] += 1
            continue
        return i, j, passed
    return None


STORES = ("ST", "INC", "DEC", "ASL", "LSR", "ROL", "ROR", "TSB", "TRB", "PH", "PE", "MV", "JS")


HEAD = re.compile(r"^(?:[0-9A-F]{6} +){1,2}(?:\$[0-9A-F]{2} +){0,4}")      # the emulator writes the address twice


def _op(line):
    """'STA $420B' of a line of the log (FORMAT)"""
    return HEAD.sub("", line)


def _axy(line):
    k = line.find(" A:")
    return line[k + 3:k + 21]


STEP = re.compile(r"(INC|DEC|STA|LDA|ADC|SBC) \$([0-9A-F]+)(,X|,Y)?(?![0-9A-F(\[])")


def _cell(line):
    """(mnemonic, address, index) of an instruction that names a memory cell, else None."""
    m = STEP.match(_op(line))
    return (m.group(1), int(m.group(2), 16), m.group(3)) if m else None


def carried(s, i, back_at, lines):
    """s goes on with the upper byte of a pointer, INC or DEC, where the other stream skips it with the branch in front
    of i and is at `back_at`: -> index at which s gets there too, or None. The cell must be the one above (or two
    above, for a 16-bit low part) the cell that the instructions in front of the branch stepped or tested."""
    if i < 2 or not _op(lines(i - 1)).startswith(("BNE", "BEQ", "BCC", "BCS")):
        return None
    top = _cell(lines(i))
    if top is None or top[0] not in ("INC", "DEC"):
        return None
    low = None
    for k in range(i - 2, max(i - 5, -1), -1):
        c = _cell(lines(k))
        if c and c[2] == top[2] and top[1] - c[1] in (1, 2):
            low = c
            break
    if low is None or low[0] not in {"INC": ("INC", "STA"), "DEC": ("DEC", "STA", "LDA")}[top[0]]:
        return None
    for k in range(i, min(i + 6, len(s))):
        if s[k] == back_at:
            return k
        c = _cell(lines(k))
        if not (c and c[0] == top[0] and c[2] == top[2] and 0 < c[1] - low[1] <= 3 or _op(lines(k)).startswith(("BNE", "BEQ", "BCC", "BCS"))):
            return None
    return None


def waited(s, i, back_at, entries, lines, want):
    """s goes on in a loop that the other stream has left for `back_at`, with the registers `want`: -> index at which s
    leaves it too, or None. A waiting loop is at most 16 instructions, stores nothing and changes no register."""
    seen, q = set(), i
    while q < len(s):
        if s[q] in entries:
            q = behind(s, q, None, lines)
            if not q:
                return None
            continue
        if s[q] == back_at and q > i:
            return q if _axy(lines(q)) == want else None
        seen.add(s[q])
        if len(seen) > 16 or _op(lines(q)).startswith(STORES):
            return None
        q += 1
    return None


def behind(s, i, back_at, lines):
    """Index after the handler that starts at i: behind the RTI that leads back to `back_at` (None: the first RTI)."""
    for k in range(i, min(len(s) - 1, i + 60000)):
        if (back_at is None or s[k + 1] == back_at) and lines(k)[7:9] and "RTI" in lines(k):
            return k + 1
    return None


class Lines:
    """Random access to the lines of a log."""

    def __init__(self, path):
        with open(path, encoding="utf-8", errors="replace") as f:
            self.t = f.read().split("\n")

    def __call__(self, i):
        return self.t[i]


def say(passed):
    if passed[0]:
        print("  interrupt moved: %d time(s), passed over" % passed[0])
    if passed[1]:
        print("  wait loop with another number of rounds: %d time(s), passed over" % passed[1])
    for what, n in passed[2].most_common(8):
        print("  pointer carry (%s): %d time(s), passed over" % (what, n))


def window(a, start, frames, d, entries):
    """Log `frames` frames after frame `start` on both ROMs -> (verdict, details). Verdicts: "same";
    "out", the two are apart before the first instruction logged; "here", the difference is inside."""
    logs = [os.path.join(d, n + ".txt") for n in "ab"]
    ps = [subprocess.Popen(command("emu diverge", "record", os.path.abspath(rom), os.path.abspath(a.inputs), str(start), str(frames), log))
          for rom, log in zip((a.a, a.b), logs)]
    if any([p.wait() for p in ps]):
        raise SystemExit(2)
    la, lb = Lines(logs[0]), Lines(logs[1])
    pa, pb = places(logs[0]), places(logs[1], Back(a.b))
    print("frames %d-%d: %d instructions in A, %d in B" % (start + 1, start + frames, len(pa), len(pb)), flush=True)
    if not pa:
        raise SystemExit("A executes nothing in these frames")
    if not pb:                                       # STP, before these frames
        return "out", None
    passed = [0, 0, collections.Counter()]
    r = first(pa, pb, entries, la, lb, a.strict, passed)
    say(passed)
    if r is None:
        stopped = [n for n, lines, p in (("A", la, pa), ("B", lb, pb)) if " STP" in lines(len(p) - 1)]
        if stopped:
            raise SystemExit("the processor of %s stopped (STP) with the same instructions behind it in both" % " and ".join(stopped))
        return "same", None
    return "out" if r[0] < 2 and r[1] < 2 and start else "here", (r, la, lb, len(pa), len(pb))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["record"]:
        record(argv[1], argv[2], int(argv[3]), int(argv[4]), argv[5])
        return 0
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--a", required=True, help="the original")
    ap.add_argument("--b", required=True, help="the moved ROM, its shift-map.tsv beside it")
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--frame", type=int, required=True, help="a frame that differs (compare.py)")
    ap.add_argument("--frames", type=int, default=5, help="frames to log at a time")
    ap.add_argument("--context", type=int, default=12, help="instructions to print before and after")
    ap.add_argument("--strict", action="store_true", help="pass over nothing: moved interrupts, wait loops, pointer carries")
    a = ap.parse_args(argv)
    d = claim(os.path.join(ROOT, "build", "emu", "diverge"))      # a second one at the same time gets diverge-2
    os.makedirs(d, exist_ok=True)
    entries = handlers(a.a)
    good, bad = -1, None                                # last window start known to be the same / to be apart
    start = max(0, a.frame - a.frames)
    back = a.frames * 4
    while True:
        verdict, details = window(a, start, a.frames, d, entries)
        if verdict == "here":
            break
        if verdict == "same":
            good = start
            if bad is None:
                print("no difference up to frame %d: take a later frame" % (start + a.frames))
                return 0
        else:
            bad = start
        if good >= 0:
            if bad - good <= 1:
                raise SystemExit("the difference starts between frames %d and %d; give more --frames" % (good, bad + a.frames))
            start = max(good + 1, min(bad - 1, (good + bad) // 2))
        else:
            start = max(0, bad - back)
            back *= 4
    (i, j, _passed), la, lb, na, nb = details
    print("first difference: instruction %d of A, %d of B" % (i + 1, j + 1))
    for name, lines, k, n in (("A", la, i, na), ("B", lb, j, nb)):
        print("--- %s" % name)
        for q in range(max(0, k - a.context), min(n, k + a.context // 2)):
            print("%s %s" % (">" if q == k else " ", lines(q)))
    print("whole logs: %s" % d)
    return 1
