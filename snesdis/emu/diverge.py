"""diverge.py -- the first instruction at which a moved ROM leaves the path of the original.

    python tools/emu/diverge.py --a ORIGINAL --b MOVED --inputs SCRIPT --frame N [--frames K] [--context 12]
                                [--sram FILE.srm]     battery RAM for both runs, as compare.py takes it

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
leaves some rounds later than the other ("wait loop"; a register it does not touch may hold an address that moved). And for a pointer that is stepped byte by byte,
`inc lo / bne + / inc hi`: the upper byte is stepped where the low byte wraps, which is another place of the
data when the data moved ("pointer carry"). Only INC or DEC of the cell right above the one that was just stepped
counts; the cells are printed, so that you can see that they are a pointer into moved data. These steps take
time: when nothing but them and what follows from them is left, the difference is timing. `--strict` passes over
nothing. How to tell a fault from timing: docs/relocation.md.

A wrong value need not change the path: it can go to the screen. When both ROMs run the same instructions up to frame
N, the bytes they send to the PPU in the frames of the log are compared: by a store, by DMA and by HDMA. The first
transfer that is not the same is printed with the instruction that put the byte into work RAM. A number that the
database takes for an address looks like this (`audit.py` calls it "sent to the PPU").

On an SA-1 cartridge the log holds the instructions of both processors in the order they ran, and each is compared with
itself. The one that leaves the path of the original first (in the log of A) is printed; when both do, the other is named. How
the two wait for each other is timing, so a wait loop of one often gets another number of rounds.
"""
import argparse
import bisect
import collections
import os
import re
import subprocess
import sys

from snesdis.cli import command
from snesdis.emu import ram
from snesdis.emu.env import M, ROOT, claim

FORMAT = "[PC,6h] [ByteCode,11h] [Disassembly][Align,48] A:[A,4h] X:[X,4h] Y:[Y,4h] S:[SP,4h] D:[D,4h] DB:[DB,2h] P:[P,8] [P,2h] [EffectiveAddress]"
MARK, MARK_COL = "[PC,6h] [ByteCode,11h]", 14         # where a line of the SA-1 has a `+` (Mesen.trace_both)


def record(rom, inputs, start, frames, out, sram=None):
    from snesdis.emu import inputs as inp
    from snesdis.emu import mesen
    src = inp.InputSource.from_file(inputs)
    ctx = type("Ctx", (), {})()
    m = mesen.Mesen(out + ".home")
    m.load(rom, sram=sram)
    ctx.m, ctx.frame, ctx.rom = m, 0, rom
    m.set_input(inp.mask_to_names(src.next(ctx)[0] or 0))

    def on_frame(m_, _f):
        ctx.frame += 1
        m.set_input(inp.mask_to_names(src.next(ctx)[0] or 0))
    if start:
        m.run(on_frame, start)
    log_from_here(m, out)
    m.run(on_frame, frames)
    m.trace_stop()
    m.close()


def log_from_here(m, out):
    """Start the log of a stopped emulator (or at a frame end), with the RAM beside it (Memory)."""
    with open(out + ".wram", "wb") as f:
        f.write(m.ram())
    m.trace_both(FORMAT, MARK)
    m.trace_start(out)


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


def places(path, back=None, sa1=False):
    """The program counter of every line of one processor: a file offset of the original, or the RAM address + 1<<24."""
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if (line[MARK_COL:MARK_COL + 1] == "+") != sa1:
                continue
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


PUSHES = re.compile(r"PH|PE|PL|JS|RT|TCS|TXS|BRK|COP")


def entered(lines):
    """The places (as places() gives them, of the original) where interrupts of the SA-1 begin: its vectors are in registers, so they are
    known by the stack: 4 bytes lower behind an instruction that leaves it alone."""
    out, last = set(), None
    for i in range(len(lines)):
        t = lines(i)
        k = t.rfind(" S:")
        s = int(t[k + 3:k + 7], 16)
        if last is not None and s == last - 4 & 0xFFFF and t[:2] == "00" and not PUSHES.match(_op(lines(i - 1))):
            a = int(t[:6], 16)
            o = M.rom_off(a)
            out.add(a | 1 << 24 if o is None else o)
        last = s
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
        met = i and j and a[i - 1] == b[j - 1]
        n = waited(a, i, b[j], entries, lines_a, _axy(lines_b(j)), met and _axy(lines_b(j - 1)))
        if n:
            i = n
            passed[1] += 1
            continue
        n = waited(b, j, a[i], entries, lines_b, _axy(lines_a(i)), met and _axy(lines_a(i - 1)))
        if n:
            j = n
            passed[1] += 1
            continue
        return i, j, passed
    return None


STORES = ("ST", "INC", "DEC", "ASL", "LSR", "ROL", "ROR", "TSB", "TRB", "PH", "PE", "MV", "JS")
IN_A = re.compile(r"(INC|DEC|ASL|LSR|ROL|ROR)(?! +[$(\[])")                # the same names on the accumulator store nothing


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


def same_registers(got, had, want, wanted):
    """Are A, X and Y of one stream (`got`) those of the other (`want`)? One that the loop left alone in both may differ, as it did in front
    of it (`had`, `wanted`; None: not known): it holds an address that has moved."""
    if got == want or not wanted:
        return got == want
    return all(g == w or g == h and w == k for g, h, w, k in zip(got.split(), had.split(), want.split(), wanted.split()))


def waited(s, i, back_at, entries, lines, want, wanted=None):
    """s goes on in a loop that the other stream has left for `back_at`, with the registers `want`: -> index at which s
    leaves it too, or None. A waiting loop is at most 16 instructions, stores nothing and changes no register.
    wanted: the registers of the other stream one instruction earlier, where both were at the same place."""
    seen, q = set(), i
    while q < len(s):
        if s[q] in entries:
            q = behind(s, q, None, lines)
            if not q:
                return None
            continue
        if s[q] == back_at and q > i:
            return q if same_registers(_axy(lines(q)), wanted and _axy(lines(i - 1)), want, wanted) else None
        seen.add(s[q])
        if len(seen) > 16 or _op(lines(q)).startswith(STORES) and not IN_A.match(_op(lines(q))):
            return None
        q += 1
    return None


def behind(s, i, back_at, lines):
    """Index after the handler that starts at i: behind the RTI that leads back to `back_at` (None: the first RTI)."""
    for k in range(i, min(len(s) - 1, i + 60000)):
        if (back_at is None or s[k + 1] == back_at) and lines(k)[7:9] and "RTI" in lines(k):
            return k + 1
    return None


class Memory:
    """The RAM and the DMA registers beside a log: what was sent to the PPU, and which line of the log stored it.
    sent: [(index of the line, register $21xx, [(byte, address it was read from, line that stored it there or None)])]
    A transfer that uses a DMA register nobody wrote since the log began is left out: what is in it is not known."""
    UNIT = (1, 2, 2, 4, 4, 4, 2, 4)                     # bytes of a line of HDMA

    def __init__(self, rom, wram):
        self.rom, self.wram = rom, bytearray(wram)
        self.by, self.io, self.port, self.sent = {}, bytearray(0x80), 0, []
        self.known = bytearray(0x80)                    # which of the DMA registers the log has set
        self.sa1 = False                                # the processor of the line that is being followed

    def ram(self, a):
        o = ram.index(a, self.sa1)
        return o if o is None or o < len(self.wram) else None

    def peek(self, a):
        o = self.ram(a)
        if o is not None:
            return self.wram[o]
        o = M.rom_off(a)
        return self.rom[o] if o is not None and o < len(self.rom) else 0

    def read(self, a):
        return self.peek(a), a, self.by.get(self.ram(a))

    def put(self, i, a, v):
        o = self.ram(a)
        if o is not None:
            self.wram[o] = v
            self.by[o] = i
        elif not a & 0x400000 and not self.sa1:
            r = a & 0xFFFF
            if r & 0xFF80 == 0x4300:
                self.io[r & 0x7F], self.known[r & 0x7F] = v, 1
            elif r == 0x2180:
                self.put(i, 0x7E0000 | self.port, v)
                self.port = self.port + 1 & 0x1FFFF
            elif 0x2181 <= r <= 0x2183:
                k = 8 * (r - 0x2181)
                self.port = (self.port & ~(0xFF << k) | v << k) & 0x1FFFF

    def store(self, i, a, v, n):
        ppu = not self.sa1 and not a & 0x400000 and a & 0xFFC0 == 0x2100
        if ppu:
            self.sent.append((i, a & 0xFFFF, [(v >> 8 * k & 0xFF, None, i) for k in range(n)]))
        for k in range(n):
            self.put(i, a + k & 0xFFFFFF, v >> 8 * k & 0xFF)
        if not a & 0x400000 and not self.sa1:
            for k in range(n):
                if (a + k) & 0xFFFF in (0x420B, 0x420C):
                    self.dma(i, v >> 8 * k & 0xFF, (a + k) & 1 == 0)

    def dma(self, i, mask, hdma):
        for r in range(0, 0x80, 16):
            if not mask >> (r >> 4) & 1:
                continue
            c, to, lo, hi, bank, n0, n1, ind = self.io[r:r + 8]
            if not all(self.known[r:r + (7 if not hdma else 8 if c & 0x40 else 5)]):
                continue
            src, bank, n = lo | hi << 8, bank << 16, n0 | n1 << 8 or 0x10000
            if hdma:
                if to < 0x40 and not c & 0x80:
                    self.sent.append((i, 0x2100 | to, list(self.table(bank, src, c, ind << 16))))
                continue
            step = 0 if c & 8 else -1 if c & 16 else 1
            if c & 0x80:                                # video memory into RAM: not followed
                continue
            if to < 0x40:
                self.sent.append((i, 0x2100 | to, [self.read(bank | src + k * step & 0xFFFF) for k in range(n)]))
            elif to == 0x80:
                for k in range(n):
                    self.put(i, 0x2180, self.peek(bank | src + k * step & 0xFFFF))
            src = src + n * step & 0xFFFF
            self.io[r + 2], self.io[r + 3], self.io[r + 5], self.io[r + 6] = src & 0xFF, src >> 8, 0, 0

    def table(self, bank, q, c, ind):
        line = 0
        while line < 240:
            k = self.peek(bank | q)
            if not k:
                return
            n = (k & 0x7F if k > 0x80 else 1) * self.UNIT[c & 7]
            at, q = q + 1, q + 1 + (2 if c & 0x40 else n)
            if c & 0x40:
                at = self.peek(bank | at & 0xFFFF) | self.peek(bank | at + 1 & 0xFFFF) << 8
            for b in range(n):
                yield self.read((ind if c & 0x40 else bank) | at + b & 0xFFFF)
            q &= 0xFFFF
            line += k & 0x7F or 128

    def step(self, i, line, sa1=False):
        from snesdis.c816 import OPS
        self.sa1 = sa1
        pc = int(line[:6], 16)
        mn, mode = OPS[self.peek(pc)]
        if mn not in STORING:
            return
        k = line.rindex(" A:")
        reg = {n: int(line[line.index(n + ":", k) + len(n) + 1:].split()[0], 16) for n in ("A", "X", "Y", "S", "D", "DB")}
        end = line[line.index(" P:", k):].split()
        p = int(end[1], 16)
        ea = re.search(r"\[\$([0-9A-F]+)\]", " ".join(end[2:]))
        n = 2 - (p >> (4 if mn[-1] in "XY" else 5) & 1)
        if mn in ("PHA", "PHX", "PHY", "PEA", "PEI", "PHD"):
            v = reg[mn[-1]] if mn in ("PHA", "PHX", "PHY", "PHD") else self.word(pc, 1)
            if mn == "PEI":
                v = self.word(0, reg["D"] + (v & 0xFF))
            n = n if mn in ("PHA", "PHX", "PHY") else 2
            self.store(i, reg["S"] + 1 - n & 0xFFFF, v, n)
        elif mn in ("MVN", "MVP"):
            self.put(i, self.peek(pc + 1) << 16 | reg["Y"], self.peek(self.peek(pc + 2) << 16 | reg["X"]))
        elif mode == "acc":
            return
        else:
            if ea is None and mode not in ("al", "alx"):
                return
            a = int(ea.group(1), 16) if ea else self.word(pc, 1) + (self.peek(pc + 3) << 16) + (reg["X"] if mode == "alx" else 0)
            if mn in ("STA", "STX", "STY", "STZ"):
                v = 0 if mn == "STZ" else reg[mn[-1]]
            else:
                full = (1 << 8 * n) - 1
                m, c = self.peek(a) | (self.peek(a + 1) << 8 if n == 2 else 0), p & 1
                v = {"INC": m + 1, "DEC": m - 1, "ASL": m << 1, "LSR": m >> 1, "ROL": m << 1 | c, "ROR": m >> 1 | c << 8 * n - 1,
                     "TSB": m | reg["A"], "TRB": m & ~reg["A"]}[mn] & full
            self.store(i, a & 0xFFFFFF, v, n)

    def word(self, a, more):
        return self.peek(a & 0xFF0000 | a + more & 0xFFFF) | self.peek(a & 0xFF0000 | a + more + 1 & 0xFFFF) << 8


STORING = frozenset("STA STX STY STZ INC DEC ASL LSR ROL ROR TSB TRB PHA PHX PHY PHD PEA PEI MVN MVP".split())


def other_picture(sent_a, sent_b, pa, pb):
    """The first transfer to the PPU that is not the same -> (transfer of A, of B, index of the byte) or None. pa, pb: the
    place of every line. The transfers are paired in their order, as long as they come from the same instruction."""
    for a, b in zip(sent_a, sent_b):
        if pa[a[0]] != pb[b[0]] or a[1] != b[1]:
            return None
        for k, (x, y) in enumerate(zip(a[2], b[2])):
            if x[0] != y[0]:
                return a, b, k
        if len(a[2]) != len(b[2]):
            return a, b, min(len(a[2]), len(b[2]))
    return None


class Lines:
    """Random access to the lines that one processor has in a log. at: the place of each in the whole log, None when the log has one processor only;
    second: the lines of the SA-1, or None."""

    def __init__(self, path):
        with open(path, encoding="utf-8", errors="replace") as f:
            self.t = f.read().split("\n")
        self.at = self.second = None
        if not any(t[MARK_COL:MARK_COL + 1] == "+" for t in self.t):
            return
        both = [(i, t) for i, t in enumerate(self.t) if t]
        self.second = object.__new__(Lines)
        for x, mark in ((self, " "), (self.second, "+")):
            x.at = [i for i, t in both if t[MARK_COL] == mark]
            x.t = [t[:MARK_COL] + " " + t[MARK_COL + 1:] for i, t in both if t[MARK_COL] == mark]
        self.second.second = None

    def __call__(self, i):
        return self.t[i]

    def __len__(self):
        return len(self.at) if self.at is not None else len(self.t) - (self.t[-1] == "")

    def in_order(self):
        """(place in the log, place among the lines of its processor, is it the SA-1?)"""
        if self.second is None:
            return ((i, i, False) for i in range(len(self)))
        return sorted([(p, i, False) for i, p in enumerate(self.at)] + [(p, i, True) for i, p in enumerate(self.second.at)])


def say(passed):
    if passed[0]:
        print("  interrupt moved: %d time(s), passed over" % passed[0])
    if passed[1]:
        print("  wait loop with another number of rounds: %d time(s), passed over" % passed[1])
    for what, n in passed[2].most_common(8):
        print("  pointer carry (%s): %d time(s), passed over" % (what, n))


def picture(roms, logs, la, lb, pa, pb):
    """The first difference in what the two logs send to the PPU, as other_picture gives it."""
    sent = []
    for rom, log, lines, p in zip(roms, logs, (la, lb), (pa, pb)):
        with open(rom, "rb") as f, open(log + ".wram", "rb") as g:
            mem = Memory(f.read(), g.read())
        if lines.second is None:
            for i in range(len(p)):
                mem.step(i, lines(i))
        else:                                       # lines of the SA-1 are named by negative numbers (line_of)
            for _place, i, second in lines.in_order():
                mem.step(-1 - i if second else i, lines.second(i) if second else lines(i), second)
        sent.append(mem.sent)
    return other_picture(sent[0], sent[1], pa, pb)


def line_of(lines, i):
    """The text of a line that picture() names."""
    return "SA-1 " + lines.second(-1 - i) if i < 0 else lines(i)


def say_picture(a, logs, la, lb, pa, pb):
    """Print that difference -> is there one?"""
    r = picture((a.a, a.b), logs, la, lb, pa, pb)
    if r is None:
        return False
    x, y, k = r
    print("the same instructions, but not the same bytes to the PPU: byte %d of a transfer to $%04X" % (k, x[1]))
    for name, (i, _reg, got), lines, n in (("A", x, la, len(pa)), ("B", y, lb, len(pb))):
        print("--- %s" % name)
        if k >= len(got):
            print("the transfer is only %d byte(s) long\n> %s" % (k, lines(i)))
            continue
        v, src, by = got[k]
        print("$%02X%s, sent by\n> %s" % (v, "" if src is None else " from %02X:%04X" % (src >> 16, src & 0xFFFF), lines(i)))
        if src is not None and by is None:
            print("it is there since before these frames, or in the ROM: more --frames show the store")
        elif by is not None and by != i:
            print("stored there by%s" % (" the SA-1" if by < 0 else ""))
            if by < 0:
                by, lines, n = -1 - by, lines.second, len(lines.second)
            for q in range(max(0, by - a.context // 2), min(n, by + 2)):
                print("%s %s" % (">" if q == by else " ", lines(q)))
    return True


def window(a, start, frames, d, entries):
    """Log `frames` frames after frame `start` on both ROMs -> (verdict, details). Verdicts: "same";
    "shown", the same instructions and another picture;
    "out", the two are apart before the first instruction logged; "here", the difference is inside."""
    logs = [os.path.join(d, n + ".txt") for n in "ab"]
    ps = [subprocess.Popen(command("emu diverge", "record", os.path.abspath(rom), os.path.abspath(a.inputs), str(start), str(frames), log,
                                   *([os.path.abspath(a.sram)] if a.sram else [])))
          for rom, log in zip((a.a, a.b), logs)]
    if any([p.wait() for p in ps]):
        raise SystemExit(2)
    la, lb = Lines(logs[0]), Lines(logs[1])
    pa, pb = places(logs[0]), places(logs[1], Back(a.b))
    print("frames %d-%d: %d instructions in A, %d in B" % (start + 1, start + frames, len(pa), len(pb)), flush=True)
    verdict, details = main_window(a, start, logs, la, lb, pa, pb, entries)
    if la.second is None or lb.second is None:
        return verdict, details
    r = second_window(a, start, logs, la.second, lb.second)
    if r is None or verdict == "out":
        return verdict, details
    if r == "out":
        return r, None
    (i, _j, _passed), sa = r[:2]
    if verdict == "here" and la.at[details[0][0]] <= sa.at[i]:
        print("  the SA-1 leaves the path as well, later: %s" % sa(i))
        return verdict, details
    print("  it is the SA-1 that leaves the path%s" % (" first; the main processor does at %s" % la(details[0][0]) if verdict == "here" else ""))
    return "here", r


def second_window(a, start, logs, la, lb):
    """The same for the lines of the SA-1: None when nothing is left but timing, "out", or the details."""
    pa, pb = places(logs[0], None, True), places(logs[1], Back(a.b), True)
    print("  SA-1: %d instructions in A, %d in B" % (len(pa), len(pb)))
    passed = [0, 0, collections.Counter()]
    r = first(pa, pb, entered(la), la, lb, a.strict, passed) if pa and pb else None
    say(passed)
    if r is None:
        return None
    return "out" if r[0] < 2 and r[1] < 2 and start else (r, la, lb, len(pa), len(pb))


def main_window(a, start, logs, la, lb, pa, pb, entries):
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
        return ("shown" if say_picture(a, logs, la, lb, pa, pb) else "same"), None
    return "out" if r[0] < 2 and r[1] < 2 and start else "here", (r, la, lb, len(pa), len(pb))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["record"]:
        record(argv[1], argv[2], int(argv[3]), int(argv[4]), *argv[5:])
        return 0
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--a", required=True, help="the original")
    ap.add_argument("--b", required=True, help="the moved ROM, its shift-map.tsv beside it")
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--frame", type=int, required=True, help="a frame that differs (compare.py)")
    ap.add_argument("--frames", type=int, default=5, help="frames to log at a time")
    ap.add_argument("--context", type=int, default=12, help="instructions to print before and after")
    ap.add_argument("--sram", metavar="FILE.srm", help="battery RAM for both runs")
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
        if verdict == "shown" and bad is None:
            print("whole logs: %s" % d)
            return 1
        if verdict in ("same", "shown"):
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
