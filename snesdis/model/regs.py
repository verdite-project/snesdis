"""Static propagation of the direct-page register D and the data bank register DB.

    rc = RegContexts(prog, asserts, entries)
    rc.run()
    rc.d[off], rc.db[off]      final value per instruction offset (see below)
    rc.win[off]                SA-1 cartridges: the block of BW-RAM that the running processor has at $6000

Values in the result:
    ("const", v)        known value
    ("frame", k)        D only: D = S at routine entry + k (a stack frame, locals are direct page)
    ("conflict",)       different known values meet here
    ("unknown",)        nothing known (entered through an unknown pointer, loaded from memory, ...)

Method
------
Every call target (JSR/JSL, call tables) and every other entry the code map has (handler
pointers, interrupt handlers, seeds) is a *function context*. Each context is analysed on its
own with symbolic entry values D0 / B0: the analysis follows branches, jumps and jump tables
but not calls; it models A, X, Y, the carry, S relative to the entry and the bytes pushed since
the entry, so that the usual idioms are exact:

    PHK / PLB                  LDA #$7E / PHA / PLB         PEA $7E7E / PLB / PLB
    PHB ... PLB                PHD ... PLD                  LDA #$0200 / TCD     PEA $0200 / PLD
    PHD / PHP / REP #$20 / TSC / SEC / SBC #n / TCD / TCS   (frame: D = S - n, locals on the stack)
    MVN / MVP                  (DB = destination bank)

D and DB are small sets of possible values ({D0, $0000} where paths differ). After a call the
state is the callee's summary: the set of its D/DB at every return, with "P" for "the value it
was called with". The entry value of a context is the join of the values at all its call
sites; contexts with no static caller take theirs from an assertion (`entry` lines in
db/seeds.txt, hand-written context.txt at the entry address), otherwise unknown. A context line inside
a routine that gives only one of D and DB leaves the other to the flow (`_silent`). The value at
an instruction is the join, over the contexts that reach it, of its symbolic value evaluated
with that context's entry values.

The block of BW-RAM at $6000-$7FFF of an SA-1 cartridge is followed in the same way, from the stores to $2224 (main
processor) and $2225 (SA-1): each processor sets its own. Code that starts without a caller has the block of a `window` line.

The contexts are analysed callees first (`_ranks`), so each one once; again only where routines
call each other in a circle.

An RTS/RTL with S not back at its entry value jumps to a pushed address and is not a return.
Paths after `TCS`/`TXS` from an unknown value (a long jump into another activation) are kept
apart, and their returns do not count as returns of the routine.
"""
import collections
import heapq

from snesdis.c816 import OPS, to_off, canon
from snesdis.mapping import M
from snesdis.model import cpu

U = None                      # unknown abstract value
CONFLICT = "X"                # used only in joins of concrete values
BOT = "B"                     # no information yet
SETMAX = 4                    # a D/DB value set larger than this becomes unknown

COND = frozenset((0x10, 0x30, 0x50, 0x70, 0x90, 0xB0, 0xD0, 0xF0))
END_OPS = frozenset((0x40, 0x6C, 0xDC, 0x00, 0x02, 0xDB, 0x42))  # RTI, JMP (a), JML [a], BRK, COP, STP, WDM
CARRY_OPS = frozenset(op for op in range(256) if OPS[op][0] in (
    "ADC", "SBC", "CMP", "CPX", "CPY", "ASL", "LSR", "ROL", "ROR", "PLP", "XCE", "RTI"))
A_WRITERS = frozenset(op for op in range(256) if OPS[op][0] in (
    "LDA", "ADC", "SBC", "AND", "ORA", "EOR", "PLA", "TXA", "TYA", "TDC", "TSC", "XBA") or
    (OPS[op][0] in ("ASL", "LSR", "ROL", "ROR", "INC", "DEC") and OPS[op][1] == "acc"))
X_WRITERS = frozenset(op for op in range(256) if OPS[op][0] in ("LDX", "TAX", "TSX", "TYX", "PLX", "INX", "DEX"))
Y_WRITERS = frozenset(op for op in range(256) if OPS[op][0] in ("LDY", "TAY", "TXY", "PLY", "INY", "DEY"))
# instructions that leave everything the analysis follows as it is
NEUTRAL = frozenset(op for op in range(256) if OPS[op][0] in ("STA", "STX", "STY", "STZ", "TSB", "TRB", "BIT", "NOP", "SEI", "CLI", "SED", "CLD", "CLV") or
                    (OPS[op][0] in ("INC", "DEC") and OPS[op][1] != "acc"))
D0 = frozenset(("D0",))
B0 = frozenset(("B0",))
W0 = frozenset(("W0",))
KEYS = ("D", "DB", "WIN")
A0 = ("A0",)                    # what A held at the entry: `pha : plb : rtl` sets DB to an argument


# ---------------------------------------------------------------- values
def lowbyte(v):
    if isinstance(v, int):
        return v & 0xFF
    if isinstance(v, tuple) and v[0] == "lo":
        return v[1]
    return U


def set_low(old, b):
    """Register after an 8-bit write of byte b."""
    if not isinstance(b, int):
        return U
    if isinstance(old, int):
        return (old & 0xFF00) | b
    if isinstance(old, tuple) and old[0] == "hi":
        return old[1] << 8 | b
    return ("lo", b)


def add16(v, n):
    if isinstance(v, int):
        return (v + n) & 0xFFFF
    if isinstance(v, tuple) and v[0] == "s":
        return ("s", v[1] + n)
    return U


def as_set(v):
    """A register value -> a D/DB value set (or U)."""
    if isinstance(v, frozenset):
        return v
    if isinstance(v, int):
        return frozenset((v,))
    if isinstance(v, tuple) and v[0] in ("s", "A0"):
        return frozenset((v,))
    return U


def no_a0(s):
    return U if s is not U and A0 in s else s


def uni(a, b):
    if a is U or b is U:
        return U
    if a == b:
        return a
    s = a | b
    return s if len(s) <= SETMAX else U


class State:
    __slots__ = ("d", "db", "s", "stk", "a", "x", "y", "c", "w")

    def __init__(self, d, db, s, stk, a, x, y, c, w=W0):
        self.d, self.db, self.s, self.stk, self.a, self.x, self.y, self.c, self.w = d, db, s, stk, a, x, y, c, w

    def key(self):
        return (self.d, self.db, self.s, self.stk, self.a, self.x, self.y, self.c, self.w)

    def copy(self):
        return State(self.d, self.db, self.s, self.stk, self.a, self.x, self.y, self.c, self.w)


def _j(a, b):
    return a if a == b else U


def _jv(a, b):
    """Join of stack item / register values: sets unite, others must be equal."""
    if a == b:
        return a
    if isinstance(a, frozenset) and isinstance(b, frozenset):
        return uni(a, b)
    return U


def join_state(p, q):
    stk = p.stk if p.stk == q.stk else None
    if stk is None and p.stk is not None and q.stk is not None and len(p.stk) == len(q.stk):
        lst = []
        for i, j in zip(p.stk, q.stk):
            if i[0] != j[0]:
                lst = None
                break
            lst.append((i[0], _jv(i[1], j[1])))
        stk = tuple(lst) if lst is not None else None
    return State(uni(p.d, q.d), uni(p.db, q.db), _j(p.s, q.s), stk, _jv(p.a, q.a), _j(p.x, q.x), _j(p.y, q.y),
                 _j(p.c, q.c), uni(p.w, q.w))


# ---------------------------------------------------------------- stack
def push(st, size, v):
    if st.s is not None:
        st.s -= size
    if st.stk is not None:
        st.stk = st.stk + ((size, v),)


def pop(st, size):
    """Pop `size` bytes -> value (int / set / U)."""
    if st.s is not None:
        st.s += size
    if st.stk is None:
        return U
    stk = list(st.stk)
    got = []
    need = size
    while need:
        if not stk:
            st.stk = None if st.s is None else ()     # popped into the caller's part of the stack
            return U
        sz, v = stk.pop()
        if sz <= need:
            got.append((sz, v))
            need -= sz
        else:
            if isinstance(v, int):
                lo, hi = v & ((1 << (8 * need)) - 1), v >> (8 * need)
            elif v == A0:
                lo, hi = v, U
            else:
                lo = hi = U
            got.append((need, lo))
            stk.append((sz - need, hi))
            need = 0
    st.stk = tuple(stk)
    if len(got) == 1:
        return got[0][1]
    val = 0
    sh = 0
    for (sz, v) in got:
        if isinstance(v, frozenset) and len(v) == 1 and isinstance(next(iter(v)), int):
            v = next(iter(v))
        if not isinstance(v, int):
            return U
        val |= v << sh
        sh += 8 * sz
    return val


def adjust_s(st, new_s):
    """S set to a value relative to the entry (TCS/TXS of a frame address)."""
    if st.s is None or new_s is None:
        st.s = new_s
        if new_s is None:
            st.stk = None
        return
    delta = st.s - new_s
    if delta > 0:
        if st.stk is not None:
            st.stk = st.stk + ((delta, U),)
    elif delta < 0 and st.stk is not None:
        n = -delta
        stk = list(st.stk)
        while n > 0 and stk:
            sz, v = stk[-1]
            if sz <= n:
                stk.pop()
                n -= sz
            else:
                stk[-1] = (sz - n, U)
                n = 0
        st.stk = tuple(stk)
    st.s = new_s


# ---------------------------------------------------------------- analysis
class RegContexts:
    def __init__(self, prog, asserts=None, entries=()):
        """asserts: {entry offset: {"D": int, "DB": int}} entry states taken as given; entries: those of them
        that an `entry` line names, so the code is entered there whatever flows into it."""
        self.p = prog
        self.asserts = asserts or {}
        self.entries = set(entries)
        self.d = {}
        self.db = {}
        self.win = {}
        self.owners = None                         # cpu.Owners, for an SA-1 cartridge
        self.sets_window = set()                   # stores that may go to $2224 or $2225

    def _graph(self):
        p = self.p
        self.site_table = {}                       # dispatch site off -> ([target offs], is_call)
        for o, tb in p.table_at.items():
            for s in filter(lambda s: s is not None, map(to_off, tb.sites)):
                ents = [t for t in (tb.entries or ()) if t is not None and p.kind[t] == 1]
                old = self.site_table.get(s)
                if old:
                    ents = old[0] + [t for t in ents if t not in old[0]]
                self.site_table[s] = (ents, tb.call)
        # indirect jumps with declared targets (db/seeds.txt `ijump`): the targets are reached by
        # flow from the jump, like jump-table entries
        slot_targets = collections.defaultdict(set)
        for site, tgt in p.immptr.items():
            if site in getattr(p, "immptr_slot", {}):
                slot_targets[p.immptr_slot[site]].add(tgt)
            j = site + p.insn[site].ln
            while j in p.insn and OPS[p.insn[j].op][0] in ("STA", "STX", "STY") and \
                    OPS[p.insn[j].op][1] in ("a", "ax", "ay", "al", "alx"):
                slot_targets[p.insn[j].val].add(tgt)
                j += p.insn[j].ln
        self.ijump_sites = {}
        for (a, slot, tg, _f, _l) in getattr(p.db, "ijumps", ()):
            s = to_off(a)
            if s is None or s not in p.insn or p.insn[s].op not in (0x6C, 0x7C, 0xDC, 0xFC, 0x60, 0x6B) and not self._into_ram(s):
                continue
            ents = set(slot_targets.get(slot, ())) if slot is not None else set()
            if p.insn[s].op != 0xDC and s < p.n:        # a jump of 16 bits stays in its bank, though routines of others use the same cell
                ents = {t for t in ents if t >= p.n or canon(t) >> 16 == canon(s) >> 16}
            for t in tg:
                o = to_off(t)
                if o is not None and o in p.insn:
                    ents.add(o)
            old = self.site_table.get(s, ([], False))
            self.site_table[s] = (old[0] + sorted(e for e in ents if e not in old[0]), old[1])
            self.ijump_sites[s] = sorted(ents)
        entries = set()
        for off in p.insn_offs:
            ins = p.insn[off]
            if ins.op in (0x20, 0x22) and ins.tgt is not None and p.kind[ins.tgt] == 1:
                entries.add(ins.tgt)
        # `per next-1 : jmp (cell)`: a call through a pointer, of the entries of a table or of an `ijump` line
        self.pointer_calls = {s for s in self.site_table if s in p.insn and (p.insn[s].op in (0x6C, 0xDC) or self._into_ram(s)) and p.is_call(p.insn[s])}
        jt = set()
        for s, (ents, call) in self.site_table.items():
            (entries if call or s in self.pointer_calls else jt).update(ents)
        self.call_entries = set(entries)
        roots = set()
        self.heuristic = set()                     # roots known only from tier 2/3 seeds
        strong = set()
        for (a, m, x, tier, func, *_r) in p.db.seeds:
            o = to_off(a)
            if o is not None and o < p.n and p.kind[o] == 1:
                roots.add(o)
                (strong if tier <= 1 else self.heuristic).add(o)
        for t in p.table_targets | p.table_places:      # handler immediates, pointer tables typed to=code
            if p.kind[t] == 1:
                roots.add(t)
        roots -= jt
        roots |= set(o for o in self.asserts if p.kind[o] == 1)
        self.roots = roots - entries
        self.heuristic -= strong | set(p.table_targets) | set(self.asserts)
        if M.mode == "sa1":
            self.owners = cpu.Owners(p, self)
            self.sets_window = {o for o, ins in p.insn.items() if OPS[ins.op][0] in ("STA", "STX", "STY", "STZ") and (
                ins.val & 0xFFFF in cpu.BWMAP and OPS[ins.op][1] in ("a", "al") or ins.val < 0x100 and ins.val | 0x2200 in cpu.BWMAP and OPS[ins.op][1] in ("d", "dx"))}

    def _into_ram(self, off):
        """A `jmp` or `jml` to a place in RAM, where the program has built the jump that goes on."""
        return self.p.insn[off].op in (0x4C, 0x5C) and self.p.insn[off].tgt is None

    @staticmethod
    def _apply(summ, cur, a=U):
        """Value after a call: summ is the callee's set of exit values ("P" = as called, "A" = the low byte
        of `a`, what A held at the call)."""
        if summ is U:
            return U
        out = frozenset()
        for v in summ:
            if v == "P":
                if cur is U:
                    return U
                out = out | cur
            elif v == "A":
                b = a if a == A0 else lowbyte(a)
                if b is U:
                    return U
                out = out | frozenset((b,))
            else:
                out = out | frozenset((v,))
        return out if len(out) <= SETMAX else U

    def _call_state(self, st, targets, off, calls):
        st = st.copy()
        dd = bb = ww = BOT
        for t in targets:
            calls.append((off, t, st.d, no_a0(st.db), st.w))
            summ = self.summary.get(t)
            rd = self._apply(summ[0], st.d) if summ else st.d
            rb = self._apply(summ[1], st.db, st.a) if summ else st.db
            rw = self._apply(summ[2], st.w) if summ else st.w
            dd = rd if dd == BOT else uni(dd, rd)
            bb = rb if bb == BOT else uni(bb, rb)
            ww = rw if ww == BOT else uni(ww, rw)
        if dd != BOT:
            st.d, st.db, st.w = dd, bb, ww
        st.a = st.x = st.y = st.c = U
        return st

    def _set_window(self, off, ins, st):
        """The state behind a store to $2224 or $2225, which the processor makes for itself."""
        mn, mode = OPS[ins.op]
        if mode == "d" and st.d != frozenset((0x2200,)):
            return st
        if mode == "dx" and (st.x != 0x2200 or st.d not in (D0, frozenset((0,)))):   # D as the routine got it: nothing else has X there
            return st
        v = 0 if mn == "STZ" else {"STA": st.a, "STX": st.x, "STY": st.y}[mn]
        if not (ins.m if mn in ("STA", "STZ") else ins.x):          # both registers: $2224 has the low byte
            first = ins.val & 0xFF == 0x24
            v = U if not isinstance(v, int) else v >> 8 if first and self.owners.of.get(off) == cpu.SA1 else v
        st = st.copy()
        st.w = as_set(lowbyte(v))
        return st

    def _step(self, off, ins, st, succ, calls, exits):
        """Apply one instruction: appends (target, state) to succ; records calls and exits."""
        p = self.p
        op = ins.op
        m, x = ins.m, ins.x
        nxt = off + ins.ln
        if op in NEUTRAL:
            succ.append((nxt, self._set_window(off, ins, st) if off in self.sets_window else st))
            return
        if op in (0x20, 0x22) and off in self.site_table:
            # `inlinetable`: the routine takes the return address off the stack and jumps to an entry of the table behind the call
            st = self._call_state(st, [ins.tgt] if ins.tgt is not None and p.kind[ins.tgt] == 1 else [], off, calls)
            succ.extend((t, st) for t in self.site_table[off][0])
            return
        if op == 0x20 or op == 0x22:
            tg = [ins.tgt] if ins.tgt is not None and p.kind[ins.tgt] == 1 else []
            succ.append((nxt, self._call_state(st, tg, off, calls)))
            return
        if op == 0xFC:                              # JSR (a,x)
            succ.append((nxt, self._call_state(st, self.site_table.get(off, ((), True))[0], off, calls)))
            return
        if off in self.pointer_calls:
            # the callee takes the address off the stack, and with an RTL the bank below it
            st = st.copy()
            pop(st, 2)
            if op in (0xDC, 0x5C) and st.stk and st.stk[-1] == (1, p.run_bank(off)):
                pop(st, 1)
            succ.append((nxt, self._call_state(st, self.site_table[off][0], off, calls)))
            return
        if off in self.ijump_sites and (op in (0x6C, 0xDC) or self._into_ram(off)):
            for t in self.ijump_sites[off]:
                succ.append((t, st))
            return
        if op == 0x60 and st.s is not None and st.s <= -2:
            # an address pushed before: RTS goes there, and that code returns to the one pushed below it
            st = st.copy()
            to = pop(st, 2)
            tg = self.site_table.get(off, ((), False))[0]
            if isinstance(to, int):
                t = to_off(p.run_bank(off) << 16 | (to + 1) & 0xFFFF)
                tg = [t] if t is not None and t in p.insn else []
            below = st.copy()
            back = pop(below, 2) if st.s <= -2 else U
            if isinstance(back, int):
                succ.append((to_off(p.run_bank(off) << 16 | (back + 1) & 0xFFFF), self._call_state(below, tg, off, calls)))
            else:
                succ.extend((t, st) for t in tg)
            return
        if op == 0x60 or op == 0x6B:
            if st.s is None or st.s == 0:
                exits.append((st.d, st.db, st.w))
            return
        if op in (0x00, 0x02) and (canon(off) in p.db.copargs or (op, ins.val) in p.db.services or (op, None) in p.db.services):
            # a service of the game: the code goes on behind its parameters, with the same D and DB
            size, bank, code = p.db.copargs.get(canon(off), (0, 0, []))
            after = self._call_state(st, (), off, calls)
            to = [] if size is None else [nxt + size]
            for (a, n, bank) in code:
                o = to_off(a)
                v = int.from_bytes(p.img[o:o + n], "little")
                to.append(to_off(v if n == 3 else bank << 16 | v))
            succ += [(t, after) for t in to if t is not None and t < p.n and p.kind[t] == 1]
            return
        if op in END_OPS:
            return
        if op == 0x7C:                              # JMP (a,x)
            for t in self.site_table.get(off, ((), False))[0]:
                succ.append((t, st))
            return
        if op in (0x4C, 0x5C, 0x80, 0x82):
            if ins.tgt is not None and p.kind[ins.tgt] == 1:
                succ.append((ins.tgt, st))
            return
        if op in COND:
            if ins.tgt is not None and p.kind[ins.tgt] == 1:
                succ.append((ins.tgt, st))
            succ.append((nxt, st))
            return
        st = st.copy()
        v = ins.val
        if op == 0x0B:                              # PHD
            push(st, 2, st.d)
        elif op == 0x2B:                            # PLD
            st.d = no_a0(as_set(pop(st, 2)))
        elif op == 0x8B:                            # PHB
            push(st, 1, st.db)
        elif op == 0xAB:                            # PLB
            st.db = as_set(pop(st, 1))
        elif op == 0x4B:                            # PHK
            push(st, 1, p.run_bank(off))
        elif op == 0x08:                            # PHP
            push(st, 1, U)
        elif op == 0x28:                            # PLP
            pop(st, 1)
            st.c = U
        elif op == 0x48:                            # PHA
            if m:
                push(st, 1, st.a if st.a == A0 else lowbyte(st.a))
            else:
                push(st, 2, U if (isinstance(st.a, tuple) and st.a[0] in ("lo", "hi")) else st.a)
        elif op == 0x68:                            # PLA
            st.a = set_low(st.a, pop(st, 1)) if m else pop(st, 2)
        elif op in (0xDA, 0x5A):                    # PHX / PHY
            r = st.x if op == 0xDA else st.y
            if x:
                push(st, 1, lowbyte(r))
            else:
                push(st, 2, U if (isinstance(r, tuple) and r[0] in ("lo", "hi")) else r)
        elif op in (0xFA, 0x7A):                    # PLX / PLY
            r = pop(st, 1) if x else pop(st, 2)
            if x:
                r = ("lo", r) if isinstance(r, int) else U
            if op == 0xFA:
                st.x = r
            else:
                st.y = r
        elif op == 0xF4:                            # PEA
            push(st, 2, v)
        elif op == 0xD4:                            # PEI
            push(st, 2, U)
        elif op == 0x62:                            # PER
            pc = p.value(off)
            push(st, 2, (pc + 3 + (v - 0x10000 if v > 0x7FFF else v)) & 0xFFFF)
        elif op == 0x5B:                            # TCD
            st.d = no_a0(as_set(st.a))
        elif op == 0x7B:                            # TDC
            st.a = st.d
        elif op == 0x3B:                            # TSC
            st.a = ("s", st.s) if st.s is not None else U
        elif op == 0xBA:                            # TSX
            st.x = ("s", st.s) if (st.s is not None and not x) else U
        elif op == 0x1B or op == 0x9A:              # TCS / TXS
            r = st.a if op == 0x1B else st.x
            if isinstance(r, int):
                st.s, st.stk = 0, ()                # stack set up afresh (LDX #$01FF / TXS)
            else:
                adjust_s(st, r[1] if isinstance(r, tuple) and r[0] == "s" else None)
        elif op in (0x44, 0x54):                    # MVP / MVN: DB = destination bank
            st.db = frozenset((v & 0xFF,))
            st.a = st.x = st.y = U
        elif op == 0x18:
            st.c = 0
        elif op == 0x38:
            st.c = 1
        elif op == 0xC2 or op == 0xE2:
            if v & 1:
                st.c = 0 if op == 0xC2 else 1
        elif op == 0xA9:                            # LDA #
            st.a = v if not m else set_low(st.a, v)
        elif op == 0xA2:
            st.x = v if not x else set_low(st.x, v)
        elif op == 0xA0:
            st.y = v if not x else set_low(st.y, v)
        elif op in (0xAA, 0xA8):                    # TAX / TAY
            a = st.a
            r = (a if isinstance(a, (int, tuple)) else U) if not x else set_low(U, lowbyte(a))
            if op == 0xAA:
                st.x = r
            else:
                st.y = r
        elif op in (0x8A, 0x98):                    # TXA / TYA
            r = st.x if op == 0x8A else st.y
            st.a = r if not m else set_low(st.a, lowbyte(r))
        elif op == 0x9B:
            st.y = st.x
        elif op == 0xBB:
            st.x = st.y
        elif op == 0xEB:                            # XBA
            if isinstance(st.a, tuple) and st.a[0] in ("lo", "hi"):      # `lda #$43 : xba : lda #$00 : tcd`
                st.a = ({"lo": "hi", "hi": "lo"}[st.a[0]], st.a[1])
            else:
                st.a = (((st.a & 0xFF) << 8) | (st.a >> 8)) if isinstance(st.a, int) else U
        elif op in (0x1A, 0x3A):                    # INC A / DEC A
            n = 1 if op == 0x1A else -1
            if m:
                b = lowbyte(st.a)
                st.a = set_low(st.a, (b + n) & 0xFF) if b is not U else U
            else:
                st.a = add16(st.a, n)
        elif op in (0xE8, 0xCA, 0xC8, 0x88):        # INX DEX INY DEY
            n = 1 if op in (0xE8, 0xC8) else -1
            r = st.x if op in (0xE8, 0xCA) else st.y
            if x:
                b = lowbyte(r)
                r = ("lo", (b + n) & 0xFF) if b is not U else U
            else:
                r = add16(r, n)
            if op in (0xE8, 0xCA):
                st.x = r
            else:
                st.y = r
        elif op in (0x69, 0xE9):                    # ADC # / SBC #
            if not m and st.c is not U:
                st.a = add16(st.a, (v + st.c) if op == 0x69 else -(v + 1 - st.c))
            else:
                st.a = U
            st.c = U
        elif op in (0x29, 0x09, 0x49):              # AND / ORA / EOR #
            a = st.a
            f = (lambda q: q & v) if op == 0x29 else (lambda q: q | v) if op == 0x09 else (lambda q: q ^ v)
            if not m and isinstance(a, int):
                st.a = f(a)
            elif m and lowbyte(a) is not U:
                st.a = set_low(a, f(lowbyte(a)) & 0xFF)
            else:
                st.a = U
        else:
            if op in A_WRITERS:
                st.a = U
            if op in X_WRITERS:
                st.x = U
            if op in Y_WRITERS:
                st.y = U
            if op in CARRY_OPS:
                st.c = U
        succ.append((nxt, st))

    def _fix(self, entry):
        """Fixed point of one context -> {(off, sw): State}."""
        insn = self.p.insn
        st0 = State(D0, B0, 0, (), A0, U, U, U)
        states = {(entry, False): st0}
        work = [(entry, False)]
        inwork = set(work)
        guard = 0
        while work and guard < 400000:
            node = work.pop()
            inwork.discard(node)
            guard += 1
            off, sw = node
            ins = insn[off]
            succ = []
            self._step(off, ins, states[node], succ, [], [])
            for (t, s2) in succ:
                if t not in insn:
                    continue
                sw2 = sw or (ins.op in (0x1B, 0x9A) and s2.s is None)
                k = (t, sw2)
                old = states.get(k)
                if old is None:
                    states[k] = s2
                elif old is s2:
                    continue
                else:
                    j = join_state(old, s2)
                    if j.key() == old.key():
                        continue
                    states[k] = j
                if k not in inwork:
                    inwork.add(k)
                    work.append(k)
        return states

    @staticmethod
    def _summ(vals, sym):
        out = set()
        for v in vals:
            if v is U:
                return U
            for a in v:
                if a == sym:
                    out.add("P")
                elif a == A0:
                    out.add("A")
                elif isinstance(a, int):
                    out.add(a)
                else:
                    return U
        return frozenset(out) if len(out) <= SETMAX else U

    def _analyse(self, entry):
        insn = self.p.insn
        states = self._fix(entry)
        calls = []
        exits = []
        for (off, sw), st in states.items():
            ins = insn[off]
            if ins.op in (0x20, 0x22, 0xFC, 0x60, 0x6B) or off in self.pointer_calls:
                self._step(off, ins, st, [], calls, [] if sw else exits)
        summ = tuple(self._summ([e[i] for e in exits], sym) for i, sym in enumerate(("D0", "B0", "W0"))) if exits else None
        sym = {}
        for (off, sw), st in states.items():
            o = sym.get(off)
            db = no_a0(st.db)
            sym[off] = (st.d, db, st.w) if o is None else (uni(o[0], st.d), uni(o[1], db), uni(o[2], st.w))
        return sym, calls, summ

    def explain(self, entry, i):
        """Debug: where register i (0 = D, 1 = DB, 2 = the window) becomes unknown or gets a second value in
        context `entry` -> [(off, why, S, stack)]."""
        insn = self.p.insn
        out = []
        for (off, sw), st in self._fix(entry).items():
            vin = (st.d, st.db, st.w)[i]
            if vin is U:
                continue
            succ = []
            self._step(off, insn[off], st, succ, [], [])
            for (t, s2) in succ:
                vout = (s2.d, s2.db, s2.w)[i]
                if vout is U or (vout != vin and (insn[off].op in (0x20, 0x22, 0xFC) or off in self.pointer_calls)):
                    ins = insn[off]
                    why = OPS[ins.op][0] + (" (switched stack)" if sw else "")
                    if ins.op in (0x20, 0x22) and ins.tgt is not None:
                        why += " callee %06X summary %s" % (canon(ins.tgt), self.summary.get(ins.tgt))
                    out.append((off, why, st.s, st.stk))
        return sorted(set(out), key=lambda t: t[0])

    # ------------------------------------------------------------ order of the contexts
    def _leads_to(self, off):
        """Instructions the one at `off` leads to, by flow or by a call, whatever the registers hold."""
        p, ins = self.p, self.p.insn[off]
        op = ins.op
        out = list(self.site_table.get(off, ((), False))[0])
        if op in (0x20, 0x22, 0x4C, 0x5C, 0x80, 0x82) or op in COND:
            if ins.tgt is not None:
                out.append(ins.tgt)
            if op in (0x4C, 0x5C, 0x80, 0x82):
                return out
        elif op in (0x00, 0x02):
            succ = []
            self._step(off, ins, State(D0, B0, 0, (), U, U, U, U), succ, [], [])
            return out + [t for (t, _s) in succ]
        elif (op in END_OPS or op in (0x60, 0x6B, 0x7C)) and off not in self.pointer_calls:
            return out
        out.append(off + ins.ln)
        return out

    def _ranks(self, contexts):
        """{context: rank}: what a context calls has a lower rank, except in a recursion. The components of
        the graph of all instructions (flow and calls) in the order Tarjan's algorithm finds them."""
        insn = self.p.insn
        index, low, comp, stack = {}, {}, {}, []
        ncomp = 0
        for root in contexts:
            if root in index:
                continue
            index[root] = low[root] = len(index)
            stack.append(root)
            walk = [(root, iter(self._leads_to(root)))]
            while walk:
                node, it = walk[-1]
                for t in it:
                    if t not in insn:
                        continue
                    if t not in index:
                        index[t] = low[t] = len(index)
                        stack.append(t)
                        walk.append((t, iter(self._leads_to(t))))
                        break
                    if t not in comp:
                        low[node] = min(low[node], index[t])
                else:
                    walk.pop()
                    if walk:
                        low[walk[-1][0]] = min(low[walk[-1][0]], low[node])
                    if low[node] == index[node]:
                        while True:
                            t = stack.pop()
                            comp[t] = ncomp
                            if t == node:
                                break
                        ncomp += 1
        return {c: (comp[c], c) for c in contexts}

    # ------------------------------------------------------------ driver
    def run(self):
        p = self.p
        self._graph()
        self.summary = {}
        self.sym = {}                  # context -> {off: (d set, db set)}
        self.calls = {}                # context -> [(site, target, d set, db set)]
        callers = collections.defaultdict(set)
        contexts = sorted(self.call_entries | self.roots)
        # called contexts first: a context is analysed again only when it takes part in a recursion
        # (or calls through an address its own code pushed, which the ranks do not know)
        rank = self._ranks(contexts)
        work = [(rank[c], c) for c in contexts]
        heapq.heapify(work)
        inwork = set(contexts)
        rounds = 0
        limit = 30 * len(contexts) + 1000
        while work:
            c = heapq.heappop(work)[1]
            inwork.discard(c)
            rounds += 1
            sym, calls, summ = self._analyse(c)
            self.sym[c] = sym
            self.calls[c] = calls
            for (_s, t, *_r) in calls:
                callers[t].add(c)
            changed = self.summary.get(c, "none") != summ
            self.summary[c] = summ
            if changed and rounds < limit:
                for cc in callers[c]:
                    if cc not in inwork:
                        inwork.add(cc)
                        heapq.heappush(work, (rank[cc], cc))
        self.rounds = rounds
        # the joins below tell a conflict from an unknown value by what they meet first: address order
        self.sym = {c: self.sym[c] for c in contexts}
        self.calls = {c: self.calls[c] for c in contexts}
        # a root with no caller and no assertion whose entry is also reached by flow from another
        # context is a continuation (a seed inside a routine), not an entry point of its own
        called = self.called = set(t for calls in self.calls.values() for (_s, t, *_r) in calls)
        reached = collections.Counter()
        for c, sym in self.sym.items():
            for o in sym:
                reached[o] += 1
        self.dropped = []
        for r in sorted(self.roots):
            if r in called or r in self.asserts or r not in self.sym:
                continue
            if reached[r] > 1:
                for o in self.sym[r]:
                    reached[o] -= 1
                del self.sym[r]
                del self.calls[r]
                self.dropped.append(r)
        # code no context reached: start a context at the first unreached instruction of each run
        seen = set()
        for sym in self.sym.values():
            seen.update(sym)
        self.orphan_roots = []
        for off in p.insn_offs:
            if off not in seen:
                sym, calls, summ = self._analyse(off)
                self.sym[off] = sym
                self.calls[off] = calls
                self.summary.setdefault(off, summ)
                seen.update(sym)
                self.orphan_roots.append(off)
        self._silent()
        self._solve_entries()
        self._final()

    def _silent(self):
        """An asserted root without a caller that gives only one register, and that the flow of another context
        reaches: the flow says what the other register holds, and this root says nothing about it. Counted as
        above, so that of two roots that reach each other one still speaks."""
        self.silent = set()                        # (root, index in KEYS)
        # what a heuristic root passes on does not count (`weak`), so it cannot speak for another
        speak = [c for c in self.sym if c not in self.orphan_roots and (c not in self.heuristic or c in self.called)]
        for i, key in enumerate(KEYS):
            reached = collections.Counter(o for c in speak for o in self.sym[c])
            for r in sorted(self.roots & set(self.asserts)):
                if key not in self.asserts[r] and r not in self.called | self.entries and r in self.sym and reached[r] > 1:
                    reached.subtract(list(self.sym[r]))
                    self.silent.add((r, i))

    @staticmethod
    def _join(a, b):
        if a == BOT:
            return b
        if b == BOT:
            return a
        if a == b:
            return a
        if a is U and b is U:
            return U
        if CONFLICT in (a, b):
            return CONFLICT
        if a is U or b is U:
            return U
        return CONFLICT

    def _eval(self, v, ent, i):
        """Symbolic value set -> concrete value (int, ('s', k), U, CONFLICT or BOT)."""
        if v is U:
            return U
        r = BOT
        for a in v:
            if a in ("D0", "B0", "W0"):
                w = ent[i]
            else:
                w = a
            r = self._join(r, w)
        return r

    def _solve_entries(self):
        ent = {}
        for c in self.sym:
            a = self.asserts.get(c, {})
            ent[c] = [a.get(key, BOT) for key in KEYS]
        # weak contexts: heuristic roots and orphan code with no caller of their own. What they
        # pass on counts only where no proven context reaches the same place.
        weak = set(c for c in self.sym if (c in self.heuristic or c in self.orphan_roots) and
                   c not in self.asserts and c not in self.called)
        self.weak = weak
        sites = collections.defaultdict(list)          # target -> [(caller ctx, d, db, window)]
        for c, calls in self.calls.items():
            for (_s, t, *vals) in calls:
                if t in self.sym:
                    sites[t].append((c, *vals))
        for t, lst in sites.items():
            strong_sites = [x for x in lst if x[0] not in weak]
            if strong_sites:
                sites[t] = strong_sites
        changed = True
        n = 0
        while changed and n < 200:
            changed = False
            n += 1
            for c in self.sym:
                a = self.asserts.get(c, {})
                lst = sites.get(c)
                for i, key in enumerate(KEYS):
                    if key in a:
                        continue
                    if not lst:
                        v = BOT if (c, i) in self.silent else self._window_of(c) if i == 2 else U
                    else:
                        v = BOT
                        for (cc, *vals) in lst:
                            v = self._join(v, self._eval(vals[i], ent[cc], i))
                    if v != ent[c][i]:
                        ent[c][i] = v
                        changed = True
        self.entry = ent

    def _window_of(self, off):
        """The block at $6000 where no caller says it: that of the `window` lines of the processors that come here."""
        if self.owners is None:
            return U
        who = self.owners.of.get(off, cpu.MAIN)
        v = {self.p.db.windows.get(name, U) for name, bit in (("main", cpu.MAIN), ("sa1", cpu.SA1)) if who & bit}
        return v.pop() if len(v) == 1 else U

    def _final(self):
        acc_d = {}
        acc_b = {}
        acc_w = {}
        strong_seen = set()
        for c, sym in self.sym.items():
            if c not in self.weak:
                strong_seen.update(sym)
        for c, sym in self.sym.items():
            ent = self.entry[c]
            weak = c in self.weak
            for off, (d, db, w) in sym.items():
                if weak and off in strong_seen:
                    continue
                acc_d[off] = self._join(acc_d.get(off, BOT), self._eval(d, ent, 0))
                acc_b[off] = self._join(acc_b.get(off, BOT), self._eval(db, ent, 1))
                acc_w[off] = self._join(acc_w.get(off, BOT), self._eval(w, ent, 2))
        for tab, acc in ((self.d, acc_d), (self.db, acc_b), (self.win, acc_w)):
            for off, v in acc.items():
                if v == BOT or v is U:
                    tab[off] = ("unknown",)
                elif v == CONFLICT:
                    tab[off] = ("conflict",)
                elif isinstance(v, tuple):
                    tab[off] = ("frame", v[1])
                else:
                    tab[off] = ("const", v)
