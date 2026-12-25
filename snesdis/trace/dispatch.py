#!/usr/bin/env python3
"""Where the trace stops: jumps whose targets the database does not know, and bytes that look like code.

    python tools/dis/dispatch.py                the open places, with a line for db/seeds.txt where one can be guessed
    python tools/dis/dispatch.py --all          also the places that are settled, and what settles them
    python tools/dis/dispatch.py --seeds        only the lines, to be read and pasted
    python tools/dis/dispatch.py --untraced     the untraced places that look like code, largest first

It traces the ROM from db/seeds.txt like trace.py, writes nothing, and looks at every instruction that takes its
target from somewhere else:

    jmp (cell), jml [cell]          the address is in RAM: `hook`, `immslot`, or a table copied there
    jmp (table,x), jsr (table,x)    a table of which no entry could be read, or that ends early
    pha / rts and its relatives     a pushed address is what RTS and RTL go to: `codetable ... minus1`
    jmp, jsr, jsl into RAM          a jump instruction or a program built there: `hook`, `overlay`
    brk, cop                        a call of the handler: `cop`, `brk`; or a stop: [trace] trap in game.toml

A guess is what the instructions right in front of the jump say: which table the value was loaded from, or which
constants are stored in the cell. It is not checked beyond "these words decode as code", so the length of a table in
particular is a guess: read the code, correct the line, write down why. A pushed value is found by following the
code backwards in a straight line; a push behind a jump or in another routine is not seen, and arguments a routine
pops for its caller can look like one.

"Looks like code" is a count, not a proof: untraced bytes that decode without a fault up to a return or a jump, with
the instructions the traced code of this game uses. Data can look like that, and code of an unusual kind can not.
"""
import argparse
import bisect
import collections
import math
import sys

from snesdis import c816
from snesdis import db as dbmod
from snesdis.build import overlays
from snesdis.c816 import OPS, TERMINATORS, canon, fa, oplen, to_off
from snesdis.mapping import M
from snesdis.trace import run as tracemod

RTS, RTL = 0x60, 0x6B
PUSH = {0x48: "A", 0xDA: "X", 0x5A: "Y"}
PULL = {0x68: 0, 0xFA: 1, 0x7A: 1}                       # -> which flag gives the size
FIXED = {0x08: 1, 0x8B: 1, 0x4B: 1, 0x0B: 2, 0x28: -1, 0xAB: -1, 0x2B: -2}
LOADS = {"LDA": "A", "LDX": "X", "LDY": "Y"}
TRANSFER = {0x8A: ("A", "X"), 0x98: ("A", "Y"), 0xAA: ("X", "A"), 0xA8: ("Y", "A"), 0x9B: ("Y", "X"), 0xBB: ("X", "Y")}
WRITES = {"A": ("PLA", "TDC", "TSC", "XBA", "ADC", "SBC", "AND", "ORA", "EOR", "ASL", "LSR", "ROL", "ROR", "INC", "DEC"),
          "X": ("PLX", "TSX", "INX", "DEX"), "Y": ("PLY", "INY", "DEY")}

def ram_cell(a):
    """One number for a cell of RAM that several banks show: its 16 bits when bank $00 has it."""
    if a >> 16 in (0x00, 0x7E, 0x80) and a & 0xFFFF < 0x2000:
        return a & 0xFFFF
    i = M.iram_off(a)
    return a if i is None else 0x3000 + i


Place = collections.namedtuple("Place", "off op what how known lines")
Source = collections.namedtuple("Source", "kind value off less")      # kind: imm, table, ram, other


class Finder:
    def __init__(self, t, img, database):
        self.t, self.img, self.db = t, img, database
        self.starts = sorted(o for o in t.iflags if t.kind[o] == 1)
        self.funcs = sorted(set(t.func_tier) | {to_off(s[0]) for s in database.seeds if to_off(s[0]) is not None})
        self.sites = {to_off(a): "codetable" for c in database.codetables for a in c[6]}
        self.sites.update({to_off(v[2]): "inlinetable" for v in database.inlinetables.values() if v[2] is not None})
        self.ijumps = {to_off(j[0]) for j in database.ijumps}
        self.ijump_slots = {j[1] for j in database.ijumps if j[1] is not None}
        self.stores = None
        self.names = {to_off(a): lb.name for a, lb in database.labels.items() if lb.name and to_off(a) is not None}

    # -- reading the code ----------------------------------------------------------------------
    def width(self, o):
        return min(self.t.iflags[o])

    def before(self, o):
        """Start of the instruction in front of o that execution comes from, or None."""
        i = bisect.bisect_left(self.starts, o) - 1
        if i < 0:
            return None
        p = self.starts[i]
        if p + oplen(self.img[p], *self.width(p)) != o or self.img[p] in TERMINATORS:
            return None
        return p

    def operand(self, o):
        return int.from_bytes(self.img[o + 1:o + oplen(self.img[o], *self.width(o))], "little")

    def run_addr(self, o):
        """The address at which the byte at o runs."""
        if o >= M.size:                                    # a program that runs from RAM
            return canon(o)
        i = bisect.bisect_right(self.starts, o) - 1
        bank = self.t.ibank.get(self.starts[i]) if i >= 0 else None
        return bank is not None and M.bank_of_run(o, bank) or canon(o)

    def bank(self, o):
        return self.t.ibank.get(o, self.run_addr(o) >> 16)

    def text(self, o):
        op, (m, x) = self.img[o], self.width(o)
        n, v = oplen(op, m, x) - 1, self.operand(o)
        mn, mode = OPS[op]
        form = {"ai": "(%s)", "ail": "[%s]", "axi": "(%s,x)", "ax": "%s,x", "alx": "%s,x", "dx": "%s,x", "ay": "%s,y", "dy": "%s,y",
                "di": "(%s)", "dil": "[%s]", "diy": "(%s),y", "dily": "[%s],y", "dxi": "(%s,x)", "sr": "%s,s", "sry": "(%s,s),y",
                "im": "#%s", "ix": "#%s", "i8": "#%s"}.get(mode, "%s")
        return mn.lower() + (" " + form % ("$%0*X" % (2 * n, v)) if n else "")

    def source(self, o, reg):
        """Where the value of a register comes from at the instruction o, going backwards in a straight line."""
        less = 0
        for _ in range(24):
            o = self.before(o)
            if o is None:
                break
            op = self.img[o]
            mn, mode = OPS[op]
            if op in TRANSFER and TRANSFER[op][0] == reg:
                reg = TRANSFER[op][1]
            elif LOADS.get(mn) == reg:
                v = self.operand(o)
                if mode in ("im", "ix"):
                    return Source("imm", v, o, less)
                if mode in ("ax", "ay", "alx"):
                    if mode == "alx" and v & 0xFFFF < 0x100 and v >> 16 not in (0x7E, 0x7F):
                        return Source("pointer", v, o, less)      # lda $010000,x: X is the address
                    if mode == "alx":
                        return Source("table" if to_off(v) is not None else "ram", v, o, less)
                    if v >= 0x8000:
                        return Source("table", self.data_bank(o, v), o, less)
                    return Source("ram", v, o, less)
                if mode in ("a", "al", "d", "dx"):
                    return Source("ram" if to_off(v) is None or mode != "al" else "other", v, o, less)
                return Source("other", None, o, less)
            elif op == 0x3A and reg == "A" or op == 0xCA and reg == "X" or op == 0x88 and reg == "Y":
                less -= 1                                  # the code makes `address - 1` itself
            elif mn in ("JSR", "JSL", "MVN", "MVP") or mn in WRITES[reg] and (mode in ("imp", "acc") or mn in ("ADC", "SBC", "AND", "ORA", "EOR")):
                return Source("other", None, o, less)
        return Source("other", None, None, less)

    def data_bank(self, o, v):
        """An absolute address of data: the bank of the code is the best guess when nothing says otherwise."""
        return self.bank(o) << 16 | v

    def pushed(self, o):
        """The push whose bytes the RTS or RTL at o takes, or None: -> (offset of the push, bytes it pushed)."""
        bal = 0
        at = o
        for _ in range(60):
            at = self.before(at)
            if at is None:
                return None
            op = self.img[at]
            m, x = self.width(at)
            if op in (0x1B, 0x9A):                         # TCS, TXS
                return None
            n = 0
            if op in PUSH:
                n = 1 if (m if op == 0x48 else x) else 2
            elif op in PULL:
                n = -(1 if (m, x)[PULL[op]] else 2)
            elif op in FIXED:
                n = FIXED[op]
            elif op in (0xF4, 0x62, 0xD4):
                n = 2
            if n > 0 and bal >= 0:
                return (at, n) if op not in (0x08, 0x0B) else None
            bal += n
        return None

    def cell_stores(self, cell):
        """[(offset of the store, register)] of every store to a RAM cell, whatever its addressing mode."""
        if self.stores is None:
            self.stores = collections.defaultdict(list)
            for o in self.starts:
                op = self.img[o]
                mn, mode = OPS[op]
                if mn in ("STA", "STX", "STY") and mode in ("a", "ax", "ay", "al", "alx", "d", "dx", "dy"):
                    v = self.operand(o)
                    self.stores[ram_cell(v)].append((o, mn[2], mode))
        return self.stores.get(cell, [])

    # -- guesses -------------------------------------------------------------------------------
    def entries(self, table, bank, less, m, x):
        """How many words from `table` on are addresses of code in `bank`: -> (count, what ended it)"""
        t, n, low = self.t, 0, 0x10000
        base = table & 0xFFFF
        while n < 512:
            ea = base + 2 * n
            o = to_off(table & 0xFF0000 | ea) if ea < 0xFFFF else None
            if o is None:
                return n, "the end of the bank"
            if t.kind[o] or t.kind[o + 1]:
                return n, "traced code"
            if n and o in t.table_bases:
                return n, "the next table"
            if ea >= low:
                return n, "the first routine it names"
            w = self.img[o] | self.img[o + 1] << 8
            tgt = bank << 16 | (w + less) & 0xFFFF
            if w in (0, 0xFFFF) and n:
                nxt = bank << 16 | (self.img[o + 2] | self.img[o + 3] << 8) + less & 0xFFFF
                if self.code(nxt, m, x):                   # an empty entry inside the table
                    n += 1
                    continue
            if not self.code(tgt, m, x):
                return n, "$%04X" % w
            if (w + less) & 0xFFFF > ea and tgt >> 16 == table >> 16:
                low = min(low, (w + less) & 0xFFFF)
            n += 1
        return n, "the limit of this search"

    def code(self, a, m, x):
        o = to_off(a)
        if o is None or o in self.t.forbid:
            return False
        if self.t.kind[o]:
            return self.t.kind[o] == 1
        self.t.strict = True
        good = self.t.plausible(a, m, x, budget=300)
        self.t.strict = False
        return good

    def table_line(self, site, src, bank, less, m, x):
        less = less + src.less
        if less not in (0, 1):
            return ["# table at %s: the code subtracts more than one from its entries" % fa(src.value)]
        n, end = self.entries(src.value, bank, less, m, x)
        if n < 2:
            return ["# table at %s? the first words do not decode as code (%s): another data bank, or records with an address inside" % (
                fa(src.value), end)]
        return ["codetable %s +$%X m%d x%d%s%s site=%s      # guess: %d words that decode as code, then %s; read at %s" % (
            fa(src.value), 2 * n, 8 if m else 16, 8 if x else 16, "" if bank == src.value >> 16 else " bank=%02X" % bank, " minus1" if less else "",
            fa(self.run_addr(site)), n, end, fa(self.run_addr(src.off)))]

    def cell_known(self, cell):
        """How the database settles an address kept in this RAM cell, or None."""
        for (c, *rest) in self.db.hooks:
            if c & 0xFFFF == cell & 0xFFFF:
                n = len(tracemod.hook_scan(self.t, self.img, [(c, *rest)]))
                return "hook $%04X, %d constant(s)" % (cell, n)
        if cell in self.ijump_slots:
            return "ijump slot=$%04X" % cell
        for s in self.db.immslots:
            if s[2] == cell:
                return "immslot $%04X" % cell
        for a in self.db.immargs:
            if a.slot == cell:
                return "immarg slot=$%04X" % cell
        return None

    def cell_lines(self, site, cell, less, m, x, depth=0):
        """-> (what settles it or None, lines) for an address that comes from a RAM cell."""
        known = self.cell_known(cell)
        if known:
            return known, []
        imm, tables, cells, fields = [], {}, set(), False
        for (o, reg, mode) in self.cell_stores(cell):
            src = self.source(o, reg)
            fields = fields or mode in ("ax", "ay", "alx", "dx", "dy")
            if src.kind == "imm":
                if not self.width(src.off)[OPS[self.img[src.off]][1] == "ix"] and self.code(self.bank(src.off) << 16 | src.value + less & 0xFFFF, m, x):
                    imm.append(src)                        # a constant that is the address of code
            elif src.kind == "table":
                tables.setdefault(src.value, (src, o))
            elif src.kind == "ram" and src.value != cell:
                cells.add(src.value)
        lines = []
        w = "m%d x%d%s" % (8 if m else 16, 8 if x else 16, " minus1" if less else "")
        if imm:
            some = " ".join("$%04X" % s.value for s in imm[:4])
            what = "%d constant(s) stored there: %s%s" % (len(imm), some, " ..." if len(imm) > 4 else "")
            if fields:
                bank = self.run_addr(site) & 0xFF0000
                end = fa(bank + 0x10000)
                lines.append("immslot %s-%s $%04X %s      # guess: %s; narrow the range to the code that means this field" % (
                    fa(bank | (0 if M.whole_bank(bank >> 16) else 0x8000)), end, cell, w, what))
            else:
                near = " ptr16" if self.img[site] in (0x6C, 0x60) else ""      # `jmp (cell)`, RTS: no bank is read from the cell
                lines.append("hook $%04X %s%s      # guess: %s" % (cell, w, near, what))
        for src, o in list(tables.values())[:6]:
            lines += self.table_line(site, src, self.run_addr(site) >> 16, less, m, x)
        for c in sorted(cells)[:4] if depth < 2 else ():
            k, more = self.cell_lines(site, c, less, m, x, depth + 1)
            if k:
                known = known or "copied from $%04X: %s" % (c, k)
            lines += more
        if known and not lines:
            return known, []
        if not lines and not depth:
            at = [fa(self.run_addr(o)) for (o, _r, _m) in self.cell_stores(cell)]
            lines.append("# $%04X is filled %s; `seed` each target, then `ijump %s <targets>` says that this place is settled" % (
                cell, "at %s, with values from a pointer or computed" % " ".join(at[:5] + ["..."] * (len(at) > 5)) if at else
                "by no store the trace knows (an indirect store, a block move)", fa(self.run_addr(site))))
        return None, list(dict.fromkeys(lines))

    # -- the places ----------------------------------------------------------------------------
    def places(self):
        """[Place]: every jump whose target is not in the instruction; `known` says what settles it, or is None."""
        out = []
        for o in self.starts:
            op = self.img[o]
            if op in (RTS, RTL):
                p = self.pushed(o)
                if p is not None:
                    out.append(self.returns(o, op, *p))
            elif op in (0x6C, 0xDC):
                out.append(self.indirect(o, op))
            elif op in (0x7C, 0xFC):
                out.append(self.jump_table(o, op))
            elif op in (0x20, 0x4C, 0x22, 0x5C):
                v = self.operand(o)
                a = v if op in (0x22, 0x5C) else self.bank(o) << 16 | v
                if to_off(a) is None and (a & 0xFFFF < 0x2000 or a >> 16 in (0x7E, 0x7F) or M.sa1_ram(a)):
                    out.append(self.into_ram(o, op, a))
                elif op in (0x20, 0x22) and to_off(a) in self.t.inline:
                    out.append(self.inline_table(o, op))
        for op in (0x00, 0x02):
            if op not in c816.TRAPS:                           # those with a `cop` or `brk` line are not in the log
                for pc in sorted({b[0] for b in self.t.badlog if self.img[to_off(b[0])] == op}):
                    out.append(Place(to_off(pc), op, "%s $%02X" % (OPS[op][0].lower(), self.img[to_off(pc) + 1]), "software interrupt", None, []))
        return sorted(out, key=lambda p: p.off)

    def returns(self, o, op, push, size):
        m, x = self.width(o)
        what = "%s after %s" % (OPS[op][0].lower(), self.text(push))
        bank = self.run_addr(o) >> 16
        known, lines, how = None, [], "pushed address"
        if o in self.sites:
            known = self.sites[o]
        elif o in self.ijumps:
            known = "ijump"
        elif self.img[push] in (0xF4, 0x62):
            known = "constant"
        elif self.img[push] == 0xD4:                       # PEI
            known, lines = self.cell_lines(o, self.operand(push), 1, m, x)
        elif size == 1 and self.img[push] in PUSH:
            src = self.source(push, PUSH[self.img[push]])
            how = "pushed address, in two halves"
            lines = ["# pushed byte by byte%s: two tables of bytes, or a cell; each target needs a `seed`" % (
                ", the last from %s" % (fa(src.value) if src.kind == "table" else "$%04X" % src.value) if src.kind in ("table", "ram") else "")]
        elif self.img[push] in PUSH:
            src = self.source(push, PUSH[self.img[push]])
            if src.kind == "imm":
                known = "constant"
            elif src.kind == "table":
                how += " from %s" % self.text(src.off)
                lines = self.table_line(o, src, bank, 1, m, x)
            elif src.kind == "ram":
                how += " from %s" % self.text(src.off)
                known, lines = self.cell_lines(o, src.value, 1 + src.less, m, x)
            elif src.kind == "pointer":
                how += " from %s" % self.text(src.off)
                lines = ["# the register is the address of a word in bank %02X: find the tables it is set to, and write for each: "
                         "codetable <range> m%d x%d minus1 site=%s" % (src.value >> 16, 8 if m else 16, 8 if x else 16, fa(self.run_addr(o)))]
            else:
                lines = ["# computed, or from a pointer: read the code in front of it"]
        else:
            lines = ["# a pushed register that is not an address: probably no jump at all"]
        return Place(o, op, what, how, known, lines)

    def indirect(self, o, op):
        cell, (m, x) = self.operand(o), self.width(o)
        rom = to_off(cell) if cell >= 0x8000 else None
        if o in self.sites or o in self.ijumps:
            known, lines = self.sites.get(o, "ijump"), []
        elif rom is not None:
            known, lines = "pointer in ROM", []
        else:
            known, lines = self.cell_lines(o, cell, 0, m, x)
        return Place(o, op, self.text(o), "through RAM" if rom is None else "through ROM", known, lines)

    def inline_table(self, o, op):
        """A call of a routine with an `inlinetable` line: the table is behind the call."""
        to = to_off(self.operand(o) if op == 0x22 else self.bank(o) << 16 | self.operand(o))
        return self.jump_table(o, op, self.run_addr(o) + (4 if op == 0x22 else 3) & 0xFFFF, self.t.inline[to])

    def jump_table(self, o, op, v=None, widths=None):
        v, (m, x) = self.operand(o) if v is None else v, widths or self.width(o)
        ents = self.t.tables.get(o, (0, (), 0))[1]
        bank = self.run_addr(o) >> 16
        how = "table at %02X:%04X" % (bank, v)
        if o in self.sites or o in self.ijumps:
            return Place(o, op, self.text(o), how, "declared", [])
        if to_off(bank << 16 | v) is None:
            return Place(o, op, self.text(o), "table in RAM", None, ["# the table is built in RAM: `seed` for each routine it can name"])
        n = len(ents)
        if o in self.t.table_limit:
            if n == self.t.table_limit[o]:
                return Place(o, op, self.text(o), how, "tablelen %d" % n, [])
            return Place(o, op, self.text(o), how, None, ["# tablelen says %d, but entry %d does not decode as code: %s" % (
                self.t.table_limit[o], n, self.word(bank, v + 2 * n))])
        # does it go on behind the word that ended it? Only an empty entry, or one that did not decode, asks for that
        stop = to_off(bank << 16 | v + 2 * n & 0xFFFF)
        odd = stop is not None and stop not in self.t.table_bases and not self.t.kind[stop] and (
            self.img[stop:stop + 2] in (b"\0\0", b"\xFF\xFF") or any(e[0] == o for e in self.t.diag["table_entry_implausible"]))
        rest, end = self.entries(bank << 16 | v + 2 * n + 2 & 0xFFFF, bank, 0, m, x) if odd else (0, "")
        total = n + 1 + rest
        if rest >= 2:
            return Place(o, op, self.text(o), how, None, ["tablelen %s %d      # guess: the trace read %d and stopped at %s; the table goes on to %s" % (
                fa(self.run_addr(o)), total, n, self.word(bank, v + 2 * n), end)])
        if n:
            return Place(o, op, self.text(o), how, "%d entries" % n, [])
        return Place(o, op, self.text(o), how, None, ["# the first word, %s, does not decode as code: is this instruction code at all, and in this bank?" % self.word(bank, v)])

    def word(self, bank, a):
        o = to_off(bank << 16 | a & 0xFFFF)
        return "$%04X" % (self.img[o] | self.img[o + 1] << 8) if o is not None else "nothing"

    def into_ram(self, o, op, a):
        cell = a & 0xFFFF if op in (0x20, 0x4C) else ram_cell(a)
        if a in self.db.skipcall or M.sa1_ram(a) and cell in {ram_cell(b) for b in self.db.skipcall}:
            return Place(o, op, self.text(o), "into RAM", "skipcall", [])
        if o in self.ijumps:
            return Place(o, op, self.text(o), "into RAM", "ijump", [])
        known = self.cell_known(cell + 1)
        lines = []
        if not known:
            if self.cell_stores(cell + 1):
                known, lines = self.cell_lines(o, cell + 1, 0, *self.width(o))
            else:
                lines = ["# no jump instruction is written there by code in the trace: a program copied to %s (`overlay`), or `hook $%04X` for its operand" % (
                    fa(a), cell + 1 & 0xFFFF)]
        return Place(o, op, self.text(o), "into RAM", known, lines)

    def routine(self, o):
        i = bisect.bisect_right(self.funcs, o) - 1
        if i < 0:
            return "?"
        f = self.funcs[i]
        return self.names.get(f) or "sub_%06X" % canon(f)


# ------------------------------------------------------------------------------------------------ untraced bytes

def looks_like_code(t, img, database, min_insn=12, min_score=0.7):
    """Untraced ROM that decodes like this game's code: -> [(start, end)], file offsets, joined where they touch.

    A stretch starts at a byte behind a return, a jump or traced code, and is decoded in a straight line to the next
    return or jump. It counts when no instruction is one the game never uses, when its branches land on its own
    instructions, its calls on ROM, and when its opcodes have the frequencies of the traced code."""
    hist = collections.Counter(img[o] for o in t.iflags if o < M.size and t.kind[o] == 1)
    total = sum(hist.values())
    if total < 200:
        return None
    score = [math.log(((hist[op] + 0.5) / (total + 128)) * 256) for op in range(256)]
    rare = {op for op in range(256) if hist[op] < max(1, total // 20000)} | {0x00, 0x02, 0x42, 0xDB}
    out = bytearray(M.size)
    skip = bytearray(min(k, 1) for k in t.kind[:M.size])
    known = [(to_off(f[0]), to_off(f[0]) + f[1] - f[0]) for f in database.fillers if to_off(f[0]) is not None] + overlays.packed_ranges(database, img)
    for s, e in known:                                     # unused space, and programs that are traced where they run
        if s < M.size:
            skip[s:e] = b"\1" * (e - s)
    for o in t.table_data_bytes() | t.tabledata | t.forbid:
        if o < M.size:
            skip[o] = 1
    bank_size = M.bank_size
    states = ((1, 1), (0, 0), (1, 0), (0, 1))
    ends = (0x60, 0x6B, 0x40, 0x4C, 0x5C, 0x80, 0x82)

    def stretch(s, m, x):
        limit = min(M.size, (s // bank_size + 1) * bank_size) - 4
        o, n, sc, at, br, calls = s, 0, 0.0, set(), [], 0
        while o < limit and n < 400:
            op = img[o]
            if skip[o] or op in rare:
                return None
            ln = oplen(op, m, x)
            at.add(o)
            n += 1
            sc += score[op]
            if n == 6 and sc < 0:
                return None
            v = int.from_bytes(img[o + 1:o + ln], "little")
            if op in c816.COND_BRANCH or op == 0x80:
                br.append(o + 2 + (v - 256 if v > 127 else v))
            elif op in (0x20, 0x4C):
                if v < 0x8000 and not M.whole_bank(canon(o) >> 16):
                    return None
                to = to_off(canon(o) & 0xFF0000 | v)
                if to is None or t.kind[to] == 2:
                    return None
                calls += t.kind[to] == 1
            elif op in (0x22, 0x5C):
                to = to_off(v)
                if to is None and v >> 16 not in (0x00, 0x7E, 0x7F, 0x80) or to is not None and t.kind[to] == 2:
                    return None
                calls += to is not None and t.kind[to] == 1
            elif op == 0xC2:
                m, x = m & ~(v >> 5) & 1, x & ~(v >> 4) & 1
            elif op == 0xE2:
                m, x = m | v >> 5 & 1, x | v >> 4 & 1
            o += ln
            if op in ends and not any(b >= o and b < o + 128 for b in br):
                break
        else:
            return None
        if n < min_insn and not (calls and n >= 5) or sc / n < min_score:
            return None
        if any(s <= b < o and b not in at or b < s - 512 for b in br):
            return None
        return o

    s = 0
    while s < M.size:
        if skip[s] or out[s] or not (s % bank_size == 0 or skip[s - 1] or out[s - 1] or img[s - 1] in (0x60, 0x6B, 0x40) or
                                     s >= 3 and img[s - 3] == 0x4C or s >= 2 and img[s - 2] == 0x80):
            s += 1
            continue
        e = max((stretch(s, m, x) or 0 for (m, x) in states))
        if e:
            out[s:e] = b"\1" * (e - s)
            s = e
        else:
            s += 1
    runs, o = [], out.find(1)
    while o >= 0:
        e = out.find(0, o)
        e = M.size if e < 0 else e
        runs.append((o, e))
        o = out.find(1, e)
    return runs


def coverage_lines(t, img, database):
    """The two lines that trace.py prints: how much of the ROM looks like code and is not traced."""
    code = sum(1 for k in t.kind[:M.size] if k)
    runs = looks_like_code(t, img, database)
    if runs is None:
        return ["untraced: too little code is known to judge the rest (%d bytes)" % code]
    n = sum(e - s for s, e in runs)
    return ["untraced: about %d more bytes in %d places look like code (%.0f%% of all that does); a build that MATCHes says nothing about them" % (
        n, len(runs), 100 * n / max(1, n + code))]


def no_return_lines(f):
    """The calls behind which the trace did not go on, by the routine that is called: it does not come back, or ends in a jump
    whose targets are not known."""
    calls = collections.defaultdict(set)
    ends = collections.defaultdict(set)
    for at, ctx in f.t.noreturn_calls():
        calls[ctx[0]].add(at)
        ends[ctx[0]] |= f.t.open_ends.get(ctx, set())
    out = []
    for a, at in sorted(calls.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        out.append("%s  %s: no return seen; not followed: the code at %s%s%s" % (
            fa(a), f.routine(to_off(a)), " ".join(fa(b) for b in sorted(at)[:6]), " ..." if len(at) > 6 else "",
            "" if not ends[a] else "; it ends in the jump at " + " ".join(fa(f.run_addr(o)) for o in sorted(ends[a])[:4])))
    if out:
        out.append("    # when it does come back: settle its last jump (`ijump <site> <targets>`), or `returns <routine> m8|m16 x8|x16`; when it takes parameters "
                   "behind the call, see `inlinetable`")
    return out


def summary_lines(t, img, database):
    open_ = [p for p in Finder(t, img, database).places() if not p.known]
    lines = coverage_lines(t, img, database)
    if open_:
        kinds = collections.Counter(p.how.split(" from ")[0].split(" at ")[0].split(",")[0] for p in open_)
        lines.append("targets unknown: %d jump(s) (%s): python tools/dis/dispatch.py lists them with lines for db/seeds.txt" % (
            len(open_), ", ".join("%s %d" % kv for kv in kinds.most_common())))
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--all", action="store_true", help="also the places that are settled")
    ap.add_argument("--seeds", action="store_true", help="only the lines for db/seeds.txt")
    ap.add_argument("--untraced", action="store_true", help="the untraced places that look like code")
    a = ap.parse_args(argv)
    database = dbmod.DB(load_code=False)
    img = tracemod.load_image(database)
    t, _bad = tracemod.run_trace(img, database)
    if a.untraced:
        runs = looks_like_code(t, img, database) or []
        joined = []
        for s, e in runs:                                  # pieces with a few bytes between them are one place
            if joined and s - joined[-1][1] < 32 and not any(t.kind[joined[-1][1]:s]):
                joined[-1] = (joined[-1][0], e, joined[-1][2] + e - s)
            else:
                joined.append((s, e, e - s))
        for s, e, n in sorted(joined, key=lambda r: -r[2]):
            print("%s-%s  %5d bytes" % (fa(canon(s)), fa(canon(e - 1) + 1), n))
        print(coverage_lines(t, img, database)[0])
        return 0
    f = Finder(t, img, database)
    places = f.places()
    open_ = [p for p in places if not p.known]
    if a.seeds:
        for line in dict.fromkeys(l for p in open_ for l in p.lines if not l.startswith("#")):
            print(line)
        return 0
    for op in (0x00, 0x02):                                # one entry for all of them: the answer is one line
        same = [p for p in open_ if p.how == "software interrupt" and p.op == op]
        if same:
            name = OPS[op][0]
            print("%s reached at %d place(s): %s%s" % (name.lower(), len(same), " ".join(fa(f.run_addr(p.off)) for p in same[:8]), " ..." if len(same) > 8 else ""))
            print("    second bytes: %s" % " ".join("$%02X" % v for v in sorted({img[p.off + 1] for p in same})[:24]))
            print('    # if the game calls its handler with it: `%s any 0`, or `%s <second byte> <bytes>` where parameters follow (docs/database.md); '
                  'if it only stops: trap = ["%s"] in game.toml. Neither if there are one or two: those are wrong paths' % (name.lower(), name.lower(), name))
    for p in places if a.all else open_:
        if p.how == "software interrupt":
            continue
        print("%s  %-26s in %-20s %s%s" % (fa(f.run_addr(p.off)), p.what, f.routine(p.off), p.how, ": " + p.known if p.known else ""))
        for line in p.lines:
            print("    " + line)
    for line in no_return_lines(f):
        print(line)
    for line in coverage_lines(t, img, database):
        print(line)
    print("%d jump(s) take their target from elsewhere: %d settled, %d open%s" % (
        len(places), len(places) - len(open_), len(open_), "; the lines above are guesses: read the code before you paste one" if open_ else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
