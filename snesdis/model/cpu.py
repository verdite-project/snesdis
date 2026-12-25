#!/usr/bin/env python3
"""Which processor of an SA-1 cartridge runs which code.

    python tools/snesdis.py cpu                    the code that the SA-1 runs, as lines for cpu.txt: alone (sa1), or as the main processor does (both)
    python tools/snesdis.py cpu --why ADDRESS...   the way from a start to this instruction, for each processor that has one
    python tools/snesdis.py cpu --unclear          operands of code that both run which name two different cells, by routine
    python tools/snesdis.py cpu --against FILE     what differs from a list with such lines

The lines of db/seeds.txt say where the SA-1 comes in: `cpu=sa1` on a `seed`, `hook`, `immarg` or `immslot`. The constant that is
stored to $2203, and the handlers for $2205 and $2207, are found without one. From there the code is followed: branches,
jumps, calls and what is behind them, jump tables, `ijump` and `codetable` lines. Everything else belongs to the main
processor. Code of the SA-1 that the main processor's code leads into belongs to both.

Where the program asks which processor runs it the ways cannot be told apart: a range in cpu.txt (docs/database.md) settles it, and
the code is followed from there with what the line says. The result stands in context.auto.txt (tools/dis/reloc.py).
"""
import collections
import re
import sys

from snesdis import cli
from snesdis.c816 import OPS, TERMINATORS, canon, fa, parse_addr, to_off
from snesdis.mapping import IRAM, IRAM_SIZE, M

MAIN, SA1 = 1, 2
BOTH = MAIN | SA1
WORDS = {"main": MAIN, "sa1": SA1, "both": BOTH}
NAMES = {v: k for k, v in WORDS.items()}

BWMAP = {0x2224: MAIN, 0x2225: SA1}         # the registers that choose the 8 KB of BW-RAM at $6000 of each processor


def window(block, a):
    """The BW-RAM that $6000-$7FFF shows, for an address there; None for the bitmap view of the SA-1 (bit 7), which is no plain memory."""
    return None if block & 0x80 else 0x400000 + (((block & 0x1F) << 13 | a & 0x1FFF) % max(M.sram_size, 0x2000))


class Owners:
    """rc: a regs.RegContexts whose graph is made. of[offset]: SA1 or BOTH; the main processor alone has no entry."""

    def __init__(self, prog, rc):
        self.p, self.rc = prog, rc
        self.of = {}
        self.told = {}                      # offset -> what a line in cpu.txt says
        self.way = {SA1: {}, MAIN: {}}      # processor -> {offset: where it came from}
        if M.mode != "sa1":
            return
        insn = prog.insn
        for c in sorted((c for c in prog.db.contexts if "cpu" in c.regs and not c.auto), key=lambda c: c.start - c.end):
            o = to_off(c.start)
            if o is not None:
                self.told.update((q, WORDS[c.regs["cpu"]]) for q in range(o, o + c.end - c.start) if q in insn)
        starts = {}
        for name in ("sa1", "main"):
            starts[name] = {to_off(a): "seed" for a, who in prog.db.seed_cpu.items() if who == name}
            starts[name].update((to_off(ip.target), "constant at " + fa(ip.site)) for ip in prog.db.immptrs if ip.cpu == name)
        sa1 = self._flood(SA1, {**{o: "cpu.txt" for o, w in self.told.items() if w & SA1}, **starts["sa1"]}, lambda o: self.told.get(o, SA1) & SA1)
        own = {}
        for o, ins in insn.items():
            if (o not in sa1 or o in self.told and self.told[o] & MAIN) and (ins.tier <= 1 or o in self.told):
                own.update((t, o) for t in self._leads_to(o) if t in sa1)
        own.update((o, w) for o, w in starts["main"].items() if o in sa1)
        both = self._flood(MAIN, own, lambda o: o in sa1 and self.told.get(o, MAIN) & MAIN)
        for o in sa1:
            self.of[o] = self.told.get(o, BOTH if o in both else SA1)

    def _leads_to(self, o):
        """As the graph has it; and a call through a cell comes back, also when the database does not say what the cell holds. So does what
        is called with an address that `pea` or `per` has pushed."""
        ins = self.p.insn[o]
        out = self.rc._leads_to(o)
        if ins.op in (0x6C, 0xDC) and self.p.is_call(ins):
            return out + [o + ins.ln]
        if ins.op in (0xF4, 0x62):
            back = ins.val + 1 + (0 if ins.op == 0xF4 else self.p.value(o) + ins.ln)
            back = to_off(self.p.run_bank(o) << 16 | back & 0xFFFF)
            if back in self.p.insn:
                return out + [back]
        return out

    def _flood(self, who, starts, enter):
        insn, way = self.p.insn, self.way[who]
        todo = [o for o in starts if o in insn and enter(o)]
        way.update((o, starts[o]) for o in todo)
        while todo:
            o = todo.pop()
            for t in self._leads_to(o):
                if t in insn and t not in way and enter(t):
                    way[t] = o
                    todo.append(t)
        return way

    def why(self, o, who):
        """The places on the way from a start to the instruction, without the steps to the next instruction. A way of the main processor
        begins where its code enters that of the SA-1."""
        out = []
        while o in self.way[who]:
            at = self.way[who][o]
            if not isinstance(at, int):
                return out + ["%s  %s" % (fa(canon(o)), at)]
            if at + self.p.insn[at].ln != o:
                out.append("%s  from %s at %s" % (fa(canon(o)), OPS[self.p.insn[at].op][0].lower(), fa(canon(at))))
            o = at
        return out


def ranges(prog, of):
    """[(start, end, who)] of the code with an entry in `of`, joined over what is no code of the other kind."""
    out = []
    for o in prog.insn_offs:
        who = of.get(o)
        if who is None:
            continue
        if out and out[-1][1] == o and out[-1][2] == who and o % M.bank_size:
            out[-1][1] = o + prog.insn[o].ln
        else:
            out.append([o, o + prog.insn[o].ln, who])
    return out


def unclear(prog):
    """Instructions that both processors run whose operand below $0800 is work RAM for one and I-RAM for the other, or in the window with two blocks."""
    out = []
    for o in prog.insn_offs:
        if prog.ctx["cpu"].get(o) == BOTH and prog.seen_address(prog.insn[o]) is not None:
            out.append(o)
    return out


def strange(prog):
    """Instructions of the SA-1 alone with an address that it does not see: a wrong way, or a wrong D or DB."""
    out = []
    for o in prog.insn_offs:
        if prog.ctx["cpu"].get(o) == SA1:
            a, _assumed = prog.plain_address(prog.insn[o])
            if a is not None and (a >> 16 in (0x7E, 0x7F) or not a & 0x400000 and IRAM_SIZE <= a & 0xFFFF < 0x2200):
                out.append((o, a))
    return out


def read_list(prog, path):
    of = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"(\w\w:\w{4})-(\w\w:\w{4})\s+(sa1|both)\b", line)
            if m:
                o = to_off(parse_addr(m[1]))
                of.update((q, WORDS[m[3]]) for q in range(o, o + parse_addr(m[2]) - parse_addr(m[1])) if q in prog.insn)
    return of


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("--why", metavar="ADDRESS", nargs="+")
    ap.add_argument("--unclear", action="store_true")
    ap.add_argument("--against", metavar="FILE")
    args = ap.parse_args(argv)
    if M.mode != "sa1":
        print("this cartridge has one processor")
        return 1
    from snesdis.model import reloc
    from snesdis.show import routine_label
    _db, prog, rc = reloc.compute()
    own = rc.owners
    if args.why:
        for text in args.why:
            o = to_off(parse_addr(text))
            if o not in prog.insn:
                raise SystemExit("%s is no instruction of the code map" % text)
            print("%s in %s: %s" % (fa(canon(o)), routine_label(prog, o), NAMES[own.of.get(o, MAIN)]))
            for who in (SA1, MAIN):
                for line in own.why(o, who):
                    print("  %-4s %s" % (NAMES[who], line))
        return 0
    if args.unclear:
        per = collections.defaultdict(list)
        for o in unclear(prog):
            per[prog.routine_of(o)].append(o)
        for r, lst in per.items():
            print("%s  %d operand(s), from %s on" % (routine_label(prog, lst[0]) if r is None else routine_label(prog, r), len(lst), fa(canon(lst[0]))))
        print("%d operand(s) in %d routine(s) are written as numbers; a RAM name with `in=<routine>` names such a cell for both" % (sum(map(len, per.values())), len(per)))
        return 0
    if args.against:
        other = read_list(prog, args.against)
        diff = {o: (own.of.get(o, MAIN), other.get(o, MAIN)) for o in prog.insn_offs if own.of.get(o, MAIN) != other.get(o, MAIN)}
        for s, e, (a, b) in ranges(prog, diff):
            print("%s-%s here %s, there %s" % (fa(canon(s)), fa(canon(e - 1) + 1), NAMES[a], NAMES[b]))
        print("%d instruction(s) differ" % len(diff))
        return 1 if diff else 0
    n = collections.Counter(own.of.values())
    for s, e, who in ranges(prog, own.of):
        at = own.way[SA1].get(s)
        print("%s-%s %s  # %s" % (fa(canon(s)), fa(canon(e - 1) + 1), NAMES[who], at if not isinstance(at, int) else "%s at %s" % (
            OPS[prog.insn[at].op][0].lower(), fa(canon(at)))))
    for o, a in strange(prog):
        print("# %s: the SA-1 has nothing at %s" % (fa(canon(o)), fa(a)))
    print("# instructions: %d of the SA-1, %d of both, %d of the main processor" % (n[SA1], n[BOTH], len(prog.insn) - n[SA1] - n[BOTH]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
