"""strayread.py -- the places where a moved ROM reads other bytes than the original.

    python tools/emu/strayread.py --a ORIGINAL --b MOVED --inputs SCRIPT --frames N [--from F] [--max 12] [--context 6]

An address that nobody declared does not make the moved ROM stop: it reads the bytes that are at the old place now, and
what goes wrong shows much later. This plays both ROMs, lines the two streams of instructions up (addresses of B are
turned back with the shift-map.tsv beside it; an interrupt that comes some instructions earlier or later is compared with
its counterpart), and follows them as long as both run the same instructions, and again from where they next do. It reports each instruction whose operand,
block move or DMA took ROM bytes from different places of the original, with the instructions before it and with the
last writes to the pointer it went through. That is where the missing hook, ptrfield, ptrarg or operand line is found.

Then the pointer is followed back through registers, RAM, the stack and block moves to the constant or the ROM word it
came from. When that is the same value in both ROMs, it is an address nobody told the database, and the line for
db/seeds.txt is printed (`ptrimm`, `ptrfield`; `unit` when the program adds a distance to a moved address; a table that is indexed from its start and ends where its lowest target
begins gets one line for all of it); --lines prints these and how far the streams agree. Such a line is a proposal: read the code, and
prefer the rule that covers the whole table or every caller. When the streams part at a jump, a return or an RTI, the address
that was jumped to is followed in the same way.

A place is reported once. The first ones are the cause of the later ones more often than not: fix from the top.
Exit status 0: no such read, and the streams stay together; 1: something was reported.
"""
import argparse
import os
import subprocess
import sys

import numpy as np

from snesdis.c816 import OPS
from snesdis.cli import command
from snesdis.emu.env import M, ROOT

FORMAT = "[ByteCode,11] [P,2h] [SP,4h] [D,4h] [DB,2h] [A,4h] [X,4h] [Y,4h][EffectiveAddress,10][Align,60]"
ROW = 61
RAM = 1 << 25                                      # a place that is not ROM: the address + RAM
MOVED_AWAY = 1 << 26                               # a byte of the moved ROM that is nothing of the original
BLOCK = (0x54, 0x44)
LONG = tuple(o for o in range(256) if OPS[o][1] == "al" and o not in (0x22, 0x5C))
CODE_EA = (0x4C, 0x20, 0x82, 0x6C, 0x7C, 0xDC, 0xFC, 0x22, 0x5C, 0x80, 0x10, 0x30, 0x50, 0x70, 0x90, 0xB0, 0xD0, 0xF0,
           0xF4, 0x62, 0x60, 0x6B, 0x40)
STORES = {"STA": "a", "STX": "x", "STY": "y", "STZ": None}
INDIRECT = ("di", "dxi", "diy", "dil", "dily")


def record(rom, inputs, start, frames, out):
    from snesdis.emu import diverge
    keep = diverge.FORMAT
    diverge.FORMAT = FORMAT
    try:
        diverge.record(rom, inputs, start, frames, out)
    finally:
        diverge.FORMAT = keep


class Stream:
    """The log of one ROM: arrays pc, op, a, x, y, d, db, p, ea (the 24-bit address of the data, or -1) and
    `at`, `src`: where the instruction and its data are in the original."""

    def __init__(self, raw, back=None):
        from snesdis.emu.traceagg import _hexcols
        n = raw.size // ROW
        t = raw[:n * ROW].reshape(n, ROW)
        if n and not ((t[:, ROW - 1] == 10).all() and (t[:, 6] == 32).all()):
            raise ValueError("unexpected layout of the log")
        h = lambda col, k: _hexcols(t, col, k).astype(np.int64)
        self.n = n
        self.pc = h(0, 6)
        self.op = h(8, 2)
        b = [np.where(t[:, c] != 32, h(c, 2), 0) for c in (11, 14, 17)]
        self.operand = b[0] | b[1] << 8 | b[2] << 16
        self.p, self.s, self.d, self.db = h(20, 2), h(23, 4), h(28, 4), h(33, 2)
        self.a, self.x, self.y = h(36, 4), h(41, 4), h(46, 4)
        ea = np.where(t[:, 51] == ord("["), h(53, 6), -1) if n else np.zeros(0, dtype=np.int64)
        ea = np.where(np.isin(self.op, LONG), self.operand, ea)
        ea = np.where(np.isin(self.op, BLOCK), (self.operand >> 8 & 0xFF) << 16 | self.x, ea)
        self.ea = np.where(np.isin(self.op, CODE_EA), -1, ea)
        self.at = place(self.pc, back)
        self.src = np.where(self.ea < 0, -1, place(np.maximum(self.ea, 0), back))

    def width(self, i):
        """Bytes the instruction reads: 1 or 2."""
        index = int(self.op[i]) in (0xA4, 0xA6, 0xAC, 0xAE, 0xB4, 0xB6, 0xBC, 0xBE, 0xC4, 0xCC, 0xE4, 0xEC)
        return 1 if int(self.p[i]) & (0x10 if index else 0x20) else 2

    def text(self, i):
        op = int(self.op[i])
        ea = "" if self.ea[i] < 0 else "  [%06X]" % self.ea[i]
        return "%06X %-4s %-4s $%-6X%-10s A:%04X X:%04X Y:%04X D:%04X DB:%02X" % (
            self.pc[i], OPS[op][0], OPS[op][1], self.operand[i], ea, self.a[i], self.x[i], self.y[i], self.d[i], self.db[i])


def place(addr, back=None):
    """24-bit addresses -> file offsets of the original; RAM and registers -> the address + RAM."""
    ok, off = M.rom_off_array(addr)
    off = off.astype(np.int64)
    if back is not None:
        u, inv = np.unique(np.where(ok, off, 0), return_inverse=True)
        off = np.array([v if v >= 0 else MOVED_AWAY - v for v in (back(int(o)) for o in u)], dtype=np.int64)[inv]
    low = (addr & 0x7FFFFF) < 0x400000
    ram = np.where(low & (addr & 0xFFFF < 0x2000), 0x7E0000 | addr & 0xFFFF, addr)
    ram = np.where(low & (addr & 0xFFFF >= 0x2000) & (addr & 0xFFFF < 0x6000), addr & 0xFFFF, ram)   # registers
    return np.where(ok, off, ram | RAM)


def pairs(a, b, entries, i=0, j=0):
    """Line the streams up -> ([(start in a, start in b, length)], None or (i, j) where they part).
    Interrupt handlers that come at different instructions are paired with each other, and more rounds of a loop that waits
    are passed over."""
    out, todo_a, todo_b = [], [], []

    def handler(s, i, back_to):
        """The index behind the RTI of the handler that begins at i, when it returns to one of these places."""
        rti = np.flatnonzero((s.op[i:i + 60000] == 0x40) & (s.s[i:i + 60000] == s.s[i]))
        e = i + int(rti[0]) + 1 if rti.size else s.n
        return e if e < s.n and s.at[e] in back_to else None

    def wait(s, i, want, todo):
        """s is in a short loop before i: the index where it comes to `want` after more rounds, or None."""
        ahead = np.flatnonzero(s.at[i:i + 5] == want)
        if ahead.size and (i < 4 or (s.op[max(0, i - 4):i] == 0x40).any()):     # the log begins inside the loop, or
                                                                                # an interrupt returned into it
            return i + int(ahead[0])
        lo = max(0, i - 20000)
        seen = lo + np.flatnonzero(s.at[lo:i + 8] == s.at[i])
        near = np.flatnonzero(np.diff(seen) <= 6)
        if not near.size:
            return None
        loop = set(s.at[seen[near[-1]]:seen[near[-1] + 1]].tolist())
        found, end = [], min(s.n, i + 60000)
        while i < end and s.at[i] != want:
            if s.at[i] in entries:
                e = handler(s, i, loop)
                if e is None:
                    return None
                found.append((i, e))
                i = e
            elif s.at[i] in loop:
                i += 1
            else:
                return None
        if i >= end:
            return None
        todo += found
        return i

    def flush():
        while todo_a and todo_b:
            (i0, i1), (j0, j1) = todo_a.pop(0), todo_b.pop(0)
            k = min(i1 - i0, j1 - j0)
            diff = np.flatnonzero(a.at[i0:i0 + k] != b.at[j0:j0 + k])
            out.append((i0, j0, int(diff[0]) if diff.size else k))
    while i < a.n and j < b.n:
        k, most, step = 0, min(a.n - i, b.n - j), 64
        while k < most:                                             # the first difference, in growing steps
            diff = np.flatnonzero(a.at[i + k:i + min(k + step, most)] != b.at[j + k:j + min(k + step, most)])
            if diff.size:
                k += int(diff[0])
                break
            k, step = min(k + step, most), step * 4
        if k:
            out.append((i, j, k))
        i, j = i + k, j + k
        if i >= a.n or j >= b.n:
            break
        if a.at[i] in entries:
            e = handler(a, i, (b.at[j],))
            if e:
                todo_a.append((i, e))
                i = e
                flush()
                continue
        if b.at[j] in entries:
            e = handler(b, j, (a.at[i],))
            if e:
                todo_b.append((j, e))
                j = e
                flush()
                continue
        # one of them still goes round in a loop that waits for an interrupt or for the hardware
        k = wait(b, j, a.at[i], todo_b)
        if k:
            j = k
            flush()
            continue
        k = wait(a, i, b.at[j], todo_a)
        if k:
            i = k
            flush()
            continue
        return sorted(out), (i, j)
    return sorted(out), None


def meet(a, b, i, j, n=64, kinds=24, far=1500000):
    """The first (i, j) from here on where both run the same n instructions, in at least `kinds` places (so not two
    rounds of a loop that waits), or None. The state of the game may differ there."""
    mul = 0x9E3779B97F4A7C15
    x, y = (s.at[k:k + far].astype(np.uint64) + np.uint64(1) for s, k in ((a, i), (b, j)))
    if min(x.size, y.size) < n:
        return None
    size = max(x.size, y.size)
    with np.errstate(over="ignore"):
        power = np.cumprod(np.full(size, mul, dtype=np.uint64))
        inverse = np.cumprod(np.full(size, pow(mul, -1, 1 << 64), dtype=np.uint64))
        h = []
        for v in (x, y):
            total = np.concatenate(([np.uint64(0)], np.cumsum(v * power[:v.size])))
            h.append((total[n:] - total[:-n]) * inverse[:v.size - n + 1])
    values, first = np.unique(h[1], return_index=True)
    at = np.minimum(np.searchsorted(values, h[0]), values.size - 1)
    for k in np.flatnonzero(values[at] == h[0]).tolist():
        if len(set(x[k:k + n].tolist())) >= kinds:
            return i + k, j + int(first[at[k]])
    return None


def follow(a, b, entries, rounds=200):
    """-> (segments, [(i, j) where the streams part]). Behind such a place it goes on where both run the same code again."""
    segs, parts = pairs(a, b, entries)
    if parts is not None and parts[0] < 1000:
        # the logs begin in the middle of a frame, and one of them just before an interrupt that the other has behind it:
        # begin at the interrupts, or at the state of the registers, that let them run together longest
        first = [np.flatnonzero(np.isin(s.at[:200000], list(entries)))[:2].tolist() for s in (a, b)]
        starts = [(i, j) for i in first[0] for j in first[1]]
        for (s, t, swap) in ((a, b, False), (b, a, True)):
            same = np.flatnonzero((t.at[:100000] == s.at[0]) & (t.a[:100000] == s.a[0]) & (t.x[:100000] == s.x[0]) & (t.y[:100000] == s.y[0]))
            starts += [(int(k), 0) if swap else (0, int(k)) for k in same[:2]]
        for (i, j) in starts:
            more, part = pairs(a, b, entries, i, j)
            if parts is not None and (part is None or part[0] > parts[0]):
                segs, parts = more, part
    parts = [] if parts is None else [parts]
    while parts and len(parts) < rounds:
        m = meet(a, b, *parts[-1])
        if m is None:
            break
        more, part = pairs(a, b, entries, *m)
        segs += more
        if part is None:
            break
        parts.append(part)
    return segs, parts


def dma(s):
    """{index of a store to $420B: {channel: (source address, control, B address, size)}} for the channels it starts."""
    regs, out = {}, {}
    low = s.ea & 0xFFFF
    io = (s.ea >= 0) & ((s.ea >> 16 & 0x7F) < 0x40) & ((low >= 0x4300) & (low < 0x4380) | (low == 0x420B) | (low == 0x420A))
    for i in np.flatnonzero(io).tolist():
        mn = OPS[int(s.op[i])][0]
        if mn not in STORES:
            continue
        r = STORES[mn]
        v = int(getattr(s, r)[i]) if r else 0
        wide = not s.p[i] & (0x10 if r in ("x", "y") else 0x20)
        cells = [(int(low[i]), v & 0xFF)] + ([(int(low[i]) + 1, v >> 8)] if wide else [])
        for c, x in cells:
            if c != 0x420B:
                regs[c] = x
                continue
            g = lambda q, k: sum(regs.get(q + z, 0) << 8 * z for z in range(k))
            out[i] = {ch: (g(0x4302 + 16 * ch, 3), g(0x4300 + 16 * ch, 1), g(0x4301 + 16 * ch, 1), g(0x4305 + 16 * ch, 2))
                      for ch in range(8) if x >> ch & 1}
    return out


class Origin:
    """Follows a 16-bit value back through the log of one ROM: ("imm", index of the instruction with the constant),
    ("rom", index of the read, address of the word) or (None, index where it could not be followed)."""

    def __init__(self, s, entries):
        self.s, self.entries = s, entries

    def reg(self, i, r, depth=0):
        """Where the value of register r before instruction i comes from."""
        s = self.s
        k = i - 1
        while k >= 0 and i - k < 200000 and depth < 40:
            op = int(s.op[k])
            mn, md = OPS[op][:2]
            wide = not s.p[k] & (0x20 if r == "a" else 0x10)
            if op == 0x40:                          # an interrupt was handled in between: on before it
                back = np.flatnonzero(np.isin(s.at[:k], list(self.entries)) & (s.s[:k] == s.s[k]))
                if not back.size:
                    return None, k
                k = int(back[-1]) - 1
                continue
            if mn == {"a": "LDA", "x": "LDX", "y": "LDY"}[r]:
                if not wide:                        # one byte: only a copy out of the ROM says where the word is
                    return ("rom", k, int(s.ea[k])) if 0 <= s.src[k] < RAM else (None, k)
                return ("imm", k) if md in ("im", "ix") else self.mem(k, int(s.ea[k]), depth + 1)
            if mn == {"a": "PLA", "x": "PLX", "y": "PLY"}[r]:
                return self.stack(k, int(s.s[k]) + 1, depth + 1) if wide else (None, k)
            moved = {"a": {"TXA": "x", "TYA": "y"}, "x": {"TAX": "a", "TYX": "y"}, "y": {"TAY": "a", "TXY": "x"}}[r]
            if mn in moved:
                return self.reg(k, moved[mn], depth + 1)
            if r == "a" and mn in ("ADC", "SBC") and wide:
                # base + offset: the address is taken to be the larger of the two
                old, new = int(s.a[k]), int(s.a[k + 1])
                other = (new - old if mn == "ADC" else old - new) & 0xFFFF
                if mn == "ADC" and other > old:
                    return ("imm", k) if md == "im" else self.mem(k, int(s.ea[k]), depth + 1)
            elif r == "a" and (mn in ("AND", "ORA", "EOR", "XBA", "TDC", "TSC", "MVN", "MVP") or md == "acc" and mn not in ("INC", "DEC")):
                return None, k
            elif r == "x" and mn in ("TSX", "MVN", "MVP") or r == "y" and mn in ("MVN", "MVP"):
                return None, k
            k -= 1
        return None, max(k, 0)

    def stack(self, i, at, depth):
        """The word at stack address `at`, as it is before instruction i."""
        s = self.s
        lo = max(0, i - 200000)
        size = np.where(np.isin(s.op[lo:i], (0x48,)) & (s.p[lo:i] & 0x20 != 0) | np.isin(s.op[lo:i], (0xDA, 0x5A)) & (s.p[lo:i] & 0x10 != 0), 1, 2)
        push = np.isin(s.op[lo:i], (0x48, 0xDA, 0x5A, 0xF4, 0xD4)) & (s.s[lo:i] == at + 1) & (size == 2)
        write = (s.ea[lo:i] & 0x7FFFFF == at) & np.isin(s.op[lo:i], (0x83, 0x85, 0x8D, 0x9D, 0x99, 0x8F, 0x9F)) & (s.p[lo:i] & 0x20 == 0)
        hit = np.flatnonzero(push | write)
        if not hit.size:
            return None, i
        k = lo + int(hit[-1])
        op = int(s.op[k])
        if op == 0xF4:
            return "imm", k
        if op == 0xD4:
            return self.mem(k, int(s.d[k] + s.operand[k]) & 0xFFFF, depth + 1)
        return self.reg(k, {0xDA: "x", 0x5A: "y"}.get(op, "a"), depth + 1)

    def mem(self, i, ea, depth=0):
        """The word at address ea, as it is before instruction i."""
        s = self.s
        if ea < 0:
            return None, i
        want = int(place(np.array([ea]))[0])
        if want < RAM:
            return "rom", i, ea
        if 0x7E0000 <= want & 0xFFFFFF < 0x7E2000:            # the stack can be anywhere there (D set to a frame on it)
            r = self.stack(i, ea & 0xFFFF, depth)
            if r[0]:
                return r
        lo = max(0, i - 3000000)
        dst = np.where(np.isin(s.op[lo:i], BLOCK), (s.operand[lo:i] & 0xFF) << 16 | s.y[lo:i], s.ea[lo:i])
        same = (dst >= 0) & (place(np.maximum(dst, 0)) == want)
        for k in (lo + np.flatnonzero(same)[::-1]).tolist():
            op = int(s.op[k])
            mn = OPS[op][0]
            if op in BLOCK:
                src = int(s.ea[k])
                return ("rom", k, src) if int(s.src[k]) < RAM else self.mem(k, src, depth + 1)
            if mn in ("STA", "STX", "STY") and depth < 40:
                r = STORES[mn]
                got = self.reg(k, r, depth + 1)
                if s.p[k] & (0x20 if r == "a" else 0x10) and got[0] != "rom":
                    return None, k
                return got
            if mn == "STZ":
                return None, k
        return None, i

    def code(self, i):
        """The address that the jump or return at i went to."""
        s = self.s
        op = int(s.op[i])
        if op in (0x6C, 0xDC):
            return self.mem(i, int(s.operand[i]) & 0xFFFF)
        if op in (0x7C, 0xFC):
            return "rom", i, int(s.pc[i]) & 0xFF0000 | int(s.operand[i] + s.x[i]) & 0xFFFF
        if op in (0x60, 0x6B, 0x40):
            return self.stack(i, int(s.s[i]) + (2 if op == 0x40 else 1), 0)
        if op in (0x20, 0x4C, 0x22, 0x5C) and s.at[i] >= RAM:       # code that was copied to RAM
            return self.mem(i, int(s.pc[i]) + 1)
        return None, i

    def data(self, i):
        """The address inside its bank that the operand of instruction i went to, without a constant base."""
        s = self.s
        md = OPS[int(s.op[i])][1]
        d = int(s.d[i]) + (int(s.operand[i]) & 0xFF)
        if md in INDIRECT:
            return self.mem(i, d + (int(s.x[i]) if md == "dxi" else 0) & 0xFFFF)
        if md in ("ax", "alx", "bm"):
            return self.reg(i, "x")
        if md == "ay":
            return self.reg(i, "y")
        return None, i


def table_at(rom, base, bank, word):
    """Entries of the table of 16-bit pointers at file offset `base`, or None. The table is taken to end where the
    lowest of its own targets begins, and the word that was read must be one of its entries."""
    n, low = 0, (base | 0xFFFF) + 1
    while base + 2 * n < low:
        at = base + 2 * n
        t = M.rom_off(bank << 16 | rom[at] | rom[at + 1] << 8)
        if t is None or t <= at or t >> 16 != base >> 16:
            return None
        low, n = min(low, t), n + 1
    return n if n > 1 and base + 2 * n == low and base <= word < low and not (word - base) & 1 else None


def table24_at(rom, base, bank, word):
    """(file offset, entries) of the 24-bit addresses around `word` in a table that begins at `base`, or None: the run in
    which the addresses rise and the bank grows by one at most. Empty entries end it."""
    if (word - base) % 3 or word < base or rom[word + 2] != bank or word - base > 0xC00:
        return None

    def at(o):
        v = int.from_bytes(rom[o:o + 3], "little")
        return v if base <= o <= len(rom) - 3 and v & 0x7FFFFF >= 0x8000 and M.rom_off(v) is not None else None

    def next_to(lo, hi):
        return lo is not None and hi is not None and lo < hi and hi >> 16 <= (lo >> 16) + 1
    first = last = word
    while next_to(at(first - 3), at(first)):
        first -= 3
    while next_to(at(last), at(last + 3)):
        last += 3
    return (first, (last - first) // 3 + 1) if last > first else None


def bank_of(s, i):
    """The bank of the pointer or table that instruction i reads through: without the index, which may carry into the next."""
    md = OPS[int(s.op[i])][1]
    index = int(s.y[i]) if md in ("dily", "diy", "ay") else int(s.x[i]) if md in ("ax", "alx") else 0
    return (int(s.ea[i]) - index) >> 16 & 0xFF


def unit_for(a, b, r, j_of, bank, end_a, end_b, size, rom_a, rom_b):
    """The `unit` line for an origin that was relocated, when the program adds a distance to the address and
    what lies there went another way: a header and the code behind it, for example."""
    from snesdis.c816 import canon, fa
    if r[0] is None or j_of(r[1]) is None:
        return None
    k, j = r[1], j_of(r[1])
    if r[0] == "imm":
        va, vb = int(a.operand[k]), int(b.operand[j])
    else:
        o, p = M.rom_off(r[2]), M.rom_off(int(b.ea[j]))
        if o is None or p is None or a.ea[k] != r[2]:
            return None
        va, vb = rom_a[o] | rom_a[o + 1] << 8, rom_b[p] | rom_b[p + 1] << 8
    d = (end_a & 0xFFFF) - va
    oa, ob = M.rom_off(bank << 16 | va), M.rom_off(end_b & 0xFF0000 | vb)
    if not 0 < d < 0x400 or oa is None or ob is None or b.back(ob) != oa or (end_b & 0xFFFF) != (vb + d & 0xFFFF):
        return None
    return "unit %s-%s" % (fa(canon(oa)), fa(canon(oa + d + size)))


def compared(a, b, i, j, code_a):
    """The `ptrimm` line when the streams part at i, j behind a comparison with a constant that is an address: the
    register holds the same place in both, and the constant is what it is in A."""
    from snesdis.c816 import canon, fa
    if i < 2 or j < 2 or OPS[int(a.op[i - 1])][1] != "r" or a.at[i - 2] != b.at[j - 2] or a.at[i - 2] >= RAM:
        return None
    r = {0xC9: "a", 0xE0: "x", 0xC0: "y"}.get(int(a.op[i - 2]))
    v = int(a.operand[i - 2])
    if r is None or a.p[i - 2] & (0x20 if r == "a" else 0x10) or v != int(b.operand[j - 2]):
        return None
    va, vb = int(getattr(a, r)[i - 2]), int(getattr(b, r)[j - 2])
    if va == vb or v not in (va, vb):
        return None
    for bank in (code_a >> 16, int(a.db[i - 2])):
        oa, ob = M.rom_off(bank << 16 | va), M.rom_off(bank << 16 | vb)
        if oa is not None and ob is not None and b.back(ob) == oa:
            return "ptrimm %s bank=%02X" % (fa(canon(int(a.at[i - 2]))), bank)
    return None


def line_for(a, b, r, j_of, bank, rom_a, rom_b, far=False):
    """The seed line for an origin, when the value there is the same in both ROMs (so it was not relocated)."""
    from snesdis.c816 import canon, fa
    if r[0] is None or j_of(r[1]) is None:
        return None
    k, j = r[1], j_of(r[1])

    def right(v):                                   # what is there did not move: the address is as it should be
        o = M.rom_off(bank << 16 | v)
        return o is None or b.back(o) == o
    if r[0] == "imm":
        v = int(a.operand[k])
        if v != int(b.operand[j]) or a.at[k] >= RAM or right(v):
            return None
        return "ptrimm %s bank=%02X" % (fa(canon(int(a.at[k]))), bank)
    o = M.rom_off(r[2])
    # the same word at the same place: read the moved ROM where its own instruction read
    at = int(b.ea[j]) if a.ea[k] == r[2] else (int(b.pc[j]) & 0xFF0000 | int(b.operand[j] + b.x[j]) & 0xFFFF)
    p = M.rom_off(at)
    if o is None or p is None or b.back(p) != o or rom_a[o:o + 2] != rom_b[p:p + 2]:
        return None
    if right(rom_a[o] | rom_a[o + 1] << 8):
        return None
    if far:
        return "ptrfield %s ptr24" % fa(canon(o)) if rom_a[o + 2] == bank else None
    base = {"alx": 0, "ax": int(a.db[k]) << 16, "ay": int(a.db[k]) << 16}.get(OPS[int(a.op[k])][1])
    base = M.rom_off(base | int(a.operand[k])) if base is not None and a.ea[k] == r[2] else None
    n = table_at(rom_a, base, bank, o) if base is not None else None
    if not n and base is not None:
        n = table24_at(rom_a, base, bank, o)
        if n:
            return "ptrfield %s ptr24 stride=3 count=%d" % (fa(canon(n[0])), n[1])
    if n:
        return "ptrfield %s ptr16 bank=%02X stride=2 count=%d" % (fa(canon(base)), bank, n)
    return "ptrfield %s ptr16 bank=%02X" % (fa(canon(o)), bank)


def dma_end(src, size, back=None):
    """The place of the last byte of a transfer: the address does not leave its bank."""
    return int(place(np.array([src & 0xFF0000 | (src + (size or 65536) - 1) & 0xFFFF]), back)[0])


def find(a, b, segs, limit, loose=1 << 60):
    """[(index in a, index in b, channel or None)] of the first `limit` places with a stray read, in order. From
    instruction `loose` of A on the games may be in different states: only a read of the same address in both counts."""
    hits = []
    for (i, j, k) in segs:
        sa, sb = a.src[i:i + k], b.src[j:j + k]
        rom = (sa >= 0) & (sb >= 0) & ((sa < RAM) | (sb < RAM))
        if i >= loose:
            rom &= a.ea[i:i + k] == b.ea[j:j + k]
        hits += [(i + q, j + q, None) for q in np.flatnonzero(rom & (sa != sb)).tolist()]
    da, db_ = dma(a), dma(b)
    where = {}
    for (i, j, k) in segs:
        for q in da:
            if i <= q < i + k:
                where[q] = j + q - i
    for q, chans in da.items():
        other = db_.get(where.get(q), {})
        for ch, (src, ctl, _b, size) in chans.items():
            if ch in other and not ctl & 0x80:
                pa, pb = int(place(np.array([src]))[0]), int(place(np.array([other[ch][0]]), b.back)[0])
                if pa == pb < RAM and not ctl & 8 and dma_end(src, size) != dma_end(other[ch][0], size, b.back):
                    hits.append((q, where[q], ch))
                if pa != pb and (pa < RAM or pb < RAM):
                    if q < loose or src == other[ch][0]:
                        hits.append((q, where[q], ch))
    out, seen = [], set()
    for h in sorted(hits, key=lambda h: h[0]):
        # once for each place and each part of the ROM it reads: another caller may bring another pointer
        key = (int(a.at[h[0]]), h[2], int(a.ea[h[0]]) >> 8)
        if key not in seen:
            seen.add(key)
            out.append(h)
    return out[:limit], len(out), da, db_


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["record"]:
        record(argv[1], argv[2], int(argv[3]), int(argv[4]), argv[5])
        return 0
    from snesdis.c816 import canon, fa
    from snesdis.emu import diverge
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--a", required=True, help="the original")
    ap.add_argument("--b", required=True, help="the moved ROM, its shift-map.tsv beside it")
    ap.add_argument("--inputs", required=True)
    ap.add_argument("--from", type=int, default=0, dest="start", help="first frame to follow (both must still agree there)")
    ap.add_argument("--frames", type=int, default=60, help="frames to follow; each is some 20,000 instructions, 1 MB of log")
    ap.add_argument("--max", type=int, default=12, help="places to report")
    ap.add_argument("--context", type=int, default=6)
    ap.add_argument("--lines", action="store_true", help="print only the lines for db/seeds.txt")
    ap.add_argument("--name", default="strayread")
    a = ap.parse_args(argv)
    d = os.path.join(ROOT, "build", "emu", a.name)
    os.makedirs(d, exist_ok=True)
    logs = [os.path.join(d, n + ".txt") for n in "ab"]
    ps = [subprocess.Popen(command("emu strayread", "record", os.path.abspath(rom), os.path.abspath(a.inputs), str(a.start), str(a.frames), log))
          for rom, log in zip((a.a, a.b), logs)]
    if any([p.wait() for p in ps]):
        return 2
    back = diverge.Back(a.b)
    sa, sb = Stream(np.fromfile(logs[0], dtype=np.uint8)), Stream(np.fromfile(logs[1], dtype=np.uint8), back)
    sb.back = back
    entries = set(v if v < 1 << 24 else int(place(np.array([v & 0xFFFFFF]))[0]) for v in diverge.handlers(a.a))
    segs, parts = follow(sa, sb, entries)
    part = parts[0] if parts else None
    hits, total, da, db_ = find(sa, sb, segs, a.max, part[0] if part else 1 << 60)
    origin = Origin(sa, entries)
    roms = [open(p, "rb").read() for p in (a.a, a.b)]
    say = (lambda *_: None) if a.lines else print
    lines = []

    def j_of(k):
        for (i, j, n) in segs:
            if i <= k < i + n:
                return j + k - i
        return None

    def propose(r, bank, far=False, ends=None):
        """Print where a value comes from, and the line for it."""
        if r[0] is None:
            say("    not followed further than:")
        else:
            say("    comes from the %s of:" % ("constant" if r[0] == "imm" else "ROM word %06X" % r[2]))
        for q in range(max(0, r[1] - 2), r[1] + 1):
            say("      %s" % sa.text(q))
        line = line_for(sa, sb, r, j_of, bank, *roms, far=far) or ends and unit_for(sa, sb, r, j_of, bank, *ends, *roms)
        if line:
            say("    line: %s" % line)
            if line not in lines:
                lines.append(line)
    say("%d instructions of A, %d of B followed%s" % (sa.n, sb.n, "" if part is None else "; the two part at instruction %d of A" % (part[0] + 1)))
    for (i, j, ch) in hits:
        if ch is None:
            say("\n%s: reads %06X in A, %06X in B%s" % (
                "instruction %d" % (i + 1), sa.ea[i], sb.ea[j], ", the same address" if sa.ea[i] == sb.ea[j] else ""))
        else:
            say("\ninstruction %d: DMA channel %d from %06X in A, %06X in B, %d bytes to $21%02X" % (
                i + 1, ch, da[i][ch][0], db_[j][ch][0], da[i][ch][3] or 65536, da[i][ch][2]))
        for q in range(max(0, i - a.context), i + 1):
            say("  %s %s" % (">" if q == i else " ", sa.text(q)))
        say("  B %s" % sb.text(j))
        if ch is None:
            propose(origin.data(i), bank_of(sa, i), ends=(int(sa.ea[i]), int(sb.ea[j]), sa.width(i)))
        else:
            src, size = da[i][ch][0], da[i][ch][3]
            if int(place(np.array([src]))[0]) == int(place(np.array([db_[j][ch][0]]), back)[0]):
                line = "unit %s-%s" % (fa(canon(M.rom_off(src))), fa(canon(M.rom_off(src) + size)))
                say("    the same place, but something was put into the range\n    line: %s" % line)
                if size and line not in lines:
                    lines.append(line)
                continue
            propose(origin.mem(i, 0x4302 + 16 * ch), src >> 16)
    if total > len(hits):
        say("\n%d more place(s)" % (total - len(hits)))
    for part in parts[:4]:
        say("\nwhere the streams part:" if part == parts[0] else "\nthey met again, and part:")
        for name, st, k in (("A", sa, part[0]), ("B", sb, part[1])):
            for q in range(max(0, k - a.context), k + 1):
                say("  %s %s" % (name, st.text(q)))
        if part[0]:
            r, op = origin.code(part[0] - 1), int(sa.op[part[0] - 1])
            line = compared(sa, sb, *part, int(sa.pc[part[0]]))
            if line:
                say("    the constant it was compared with is an address\n    line: %s" % line)
                lines.append(line)
            if r[0] or op in (0x6C, 0xDC, 0x60, 0x6B, 0x40):
                propose(r, int(sa.pc[part[0]]) >> 16, far=op in (0x22, 0x5C),
                        ends=(int(sa.pc[part[0]]), int(sb.pc[part[1]]), 1))
    if a.lines:
        print("# %d of %d instructions followed" % (sum(k for _i, _j, k in segs), sa.n))
    say("\nlines for db/seeds.txt: %d" % len(lines))
    for line in lines:
        print(line)
    if len(parts) > 4:
        say("\n%d more places where they part; %d of %d instructions followed" % (len(parts) - 4, sum(k for _i, _j, k in segs), sa.n))
    if not hits and not parts:
        say("no stray read")
        return 0
    return 1
