"""`--shift shuffle=SEED`: the blocks of every memory area in another order (docs/relocation.md).

A block is a piece between two places where the source can be cut: a routine nothing falls into, a typed table, a codec
range, a jump table, named data behind code. No byte is added and none is left out, so this needs no free space; it parts
nearly all neighbours, as padding does.

    plan(g, area)        -> Runs of the area: where it is cut, and what stays in its place
    Run.order(seed)      -> [(start, end)] in the new order
    assemble(...)        the source of an area with its blocks in that order, all in the file of its first region

Where two blocks are not cut apart (`cuts`): execution falls from one into the other; a short branch goes over the edge, so the
distance of a branch never changes; a name that is only known in one routine is used on both sides; a `unit`, the parameters of a
service call or a pointer lies over it; an operand line names what follows as `Label+N` of what is in front; nothing names what follows,
so it belongs to what is in front of it.

What keeps its place (`pinned`): `fixed` files; a block that goes on in the area before or behind; under HiROM, a block over the
middle of a bank, and no other block changes its half, since the banks $00-$3F and $80-$BF show only the upper one; and blocks with
an `align` line, unless cutting only at one remainder (below) leaves more to move.

`keep=N`: only places to cut with the same remainder modulo N are used. Every block between two of them is a multiple of N long, so
every byte moves by one, in any order.
"""
import bisect
import hashlib
from math import gcd

from snesdis.c816 import OPS, canon, to_off
from snesdis.build import shiftcheck
from snesdis.mapping import M

BLOCK = "\0block"                       # in the lines of a source file: a block starts here


def cuts(g, regs, lo, hi, labels=False):
    """The places in lo < o < hi where the source may be cut. `labels`: also at every name in untyped data."""
    p, special = g.p, g._special
    named = [o for o in g.lab_offs[bisect.bisect_right(g.lab_offs, lo):bisect.bisect_left(g.lab_offs, hi)] if not p.labels[o].cheap]
    found = {o for o in named if o in special or p.kind[o] == 1 or p.kind[o] == 0 and p.kind[o - 1] != 0}
    found |= {r.off for r in regs if r.off in p.labels and not p.labels[r.off].cheap and lo < r.off < hi}
    found |= {o for o in g._special_offs[bisect.bisect_right(g._special_offs, lo):bisect.bisect_left(g._special_offs, hi)] if p.kind[o - 1] == 0}
    if labels:
        inside = [(o, special[o][1]) for o in g._special_offs]
        starts = [o for o, _e in inside]
        for o in named:
            i = bisect.bisect_right(starts, o) - 1
            if p.kind[o] == 0 and (i < 0 or inside[i][1] <= o):
                found.add(o)
    bounds = set(p.scope_bounds)
    found = {o for o in found if not p.falls_into(o) and (p.kind[o - 1] == 0 or p.prev_insn(o) is not None) and
             (o in bounds or not p.frame_defs.get(p.scope_of(o)))}
    good, far, k = [], -1, 0
    spans = sorted(_together(g, lo, hi))
    for o in sorted(found):
        while k < len(spans) and spans[k][0] < o:
            far = max(far, spans[k][1])
            k += 1
        if far < o:
            good.append(o)
    return good


def _together(g, lo, hi):
    """(first, last) offsets with no cut between them: none at first < o <= last."""
    p = g.p
    out = [(uo, ue - 1) for (uo, ue, _f, _l) in g._units_near(lo, hi)]
    out += [(s, e - 1) for s, e in zip(g._param_starts, g._param_ends)]
    out += [(o, o + p.ptr_fields[o][0] - 1) for o in p.ptr_field_offs[bisect.bisect_left(p.ptr_field_offs, lo):bisect.bisect_left(p.ptr_field_offs, hi)]]
    # a 16-bit branch reaches every place of its bank for the processor, but the linker takes it for one of +-32 KB
    modes = ("r", "rl") if hi - lo > 0x7F00 else ("r",)
    for o in p.insn_offs[bisect.bisect_left(p.insn_offs, lo):bisect.bisect_left(p.insn_offs, hi)]:
        ins = p.insn[o]
        if OPS[ins.op][1] in modes and ins.tgt is not None:
            out.append((min(o, ins.tgt), max(o, ins.tgt)))
    for o in g.lab_offs[bisect.bisect_left(g.lab_offs, lo):bisect.bisect_left(g.lab_offs, hi)]:
        if p.labels[o].cheap:                                       # @name: known only up to the next global label
            sites = [s for t in range(o, o + 4) if p.anchor(t)[0] == o for (s, _k) in p.refs.get(t, ())] + list(p.override_sites.get(o, ()))
            out += [(min(o, s), max(o, s)) for s in sites]
    return out + [t for t in _reach(g) if lo <= t[0] < hi]


def _reach(g):
    """[(offset of a label, offset of the place an operand line calls `Label+N`)]: so much belongs to the label."""
    if g.reach is None:
        fields = []
        for a in g.p.db.operands:
            o = to_off(a)
            if o in g.p.insn:
                shiftcheck._operand_fields(g.p, g.p.insn[o], fields, [], [])
        g.reach = sorted({(f.anchor, f.target) for f in fields if f.anchor is not None and f.target is not None and f.anchor < f.target})
    return g.reach


def _goes_on(g, o):
    """Does something lie over the edge of a file at o, so that both sides stay where they are?"""
    p = g.p
    if not 0 < o < M.size:
        return False
    if p.falls_into(o) or any(uo < o < ue for (uo, ue, _f, _l) in g._units_near(o, o + 1)):
        return True
    return p.kind[o - 1] == 0 and p.kind[o] == 0 and o not in p.labels and o not in g._special and not any(e == o for (_o, e) in g.end_runs)


class Run:
    """The files of an area between two that do not move: `starts` of its blocks, `end`."""

    def __init__(self, starts, end, pinned=(), walls=(), kept=1):
        self.starts, self.end = starts, end
        self.pinned = set(pinned)               # starts of blocks that stay where they are
        self.walls = set(walls)                 # starts of blocks that no block from the other side may pass
        self.kept = kept                        # every byte moves by a multiple of this

    def blocks(self):
        return list(zip(self.starts, self.starts[1:] + [self.end]))

    def zones(self):
        """[(True for blocks to be put in another order, [block numbers])]"""
        out = []
        for i, o in enumerate(self.starts):
            free = o not in self.pinned
            if free and out and out[-1][0] and o not in self.walls:
                out[-1][1].append(i)
            else:
                out.append((free, [i]))
        return [(free and len(z) > 1, z) for free, z in out]

    def movable(self):
        return sum(len(z) for free, z in self.zones() if free)

    def order(self, seed):
        blocks, out = self.blocks(), []
        for free, zone in self.zones():
            out += [blocks[i] for i in (mix(zone, lambda i: canon(self.starts[i]), seed) if free else zone)]
        return out


def mix(numbers, key, seed):
    """Consecutive numbers in an order that the seed gives (a hash of it and of the key of each), and in which none follows the one it
    followed before. The hash, not `random`: the same seed must give the same ROM with every version of Python."""
    rest = sorted(numbers, key=lambda i: (hashlib.sha1(b"%d:%d" % (seed, key(i))).digest(), i))
    first, last = numbers[0], numbers[-1]
    out = []
    while rest:
        before = out[-1] if out else first - 1                      # what stands in front of them stays
        n = next((i for i, x in enumerate(rest) if x != before + 1), None)
        if n is None:                                               # only the successor of the last one is left
            out.insert(len(out) - 1, rest.pop(0))
        else:
            out.append(rest.pop(n))
    if len(out) > 1 and out[-1] == last:                            # and what stands behind them
        out.pop()
        at = max(len(out) - 2, 0)
        out.insert(at if at == 0 or out[at - 1] != last - 1 else at + 1, last)
    return out


def _make_run(g, regs, spec):
    p = g.p
    lo, hi = regs[0].off, g.stop.get(regs[-1].off, regs[-1].offend)
    if hi <= lo:
        return Run([lo], lo)
    places = cuts(g, regs, lo, hi, spec.get("labels"))
    keep = spec.get("keep", 1)
    rules = []
    for (s, e, n, _f, _l) in g.db.aligns:
        o = to_off(s)
        if o is not None and o < hi and o + (e - s) > lo:
            rules.append((o, o + (e - s), n))

    def build(n, stay):
        inner = places
        if n > 1:
            classes = {}
            for o in places:
                classes.setdefault(o % n, []).append(o)
            inner = max(classes.values(), key=len, default=[])
        run = Run([lo] + inner, hi, kept=n)
        first, last = run.blocks()[0], run.blocks()[-1]
        if (first[1] - first[0]) % n or _goes_on(g, lo):
            run.pinned.add(first[0])
        if (last[1] - last[0]) % n or hi == regs[-1].offend and _goes_on(g, hi):
            run.pinned.add(last[0])
        half = (canon(lo) & ~0xFFFF | 0x8000) - canon(lo) + lo
        for (a, b) in run.blocks():
            if any(a < e and s < b for (s, e, _n) in stay):
                run.pinned.add(a)
            if M.mode != "lorom" and a < half < b:
                run.pinned.add(a)
            elif M.mode != "lorom" and a == half:
                run.walls.add(a)
        return run

    if not rules:
        return build(keep, ())
    every = keep
    for (_o, _e, n) in rules:
        every = every * n // gcd(every, n)
    return max(build(every, ()), build(keep, rules), key=Run.movable)


def plan(g, area, spec):
    """-> [Run or region]: the area from its start to its end; a region stands for a `fixed` file."""
    out, regs = [], []
    for r in area[5] + [None]:
        fixed = r is not None and getattr(r, "fixed", False)
        if regs and (r is None or fixed or regs[-1].offend != r.off):
            out.append(_make_run(g, regs, spec))
            regs = []
        if fixed:
            out.append(r)
        elif r is not None:
            regs.append(r)
    return out


def layout(g, parts, seed):
    """-> [(start, end)] of everything the area emits, in the new order."""
    return [t for x in parts for t in (x.order(seed) if isinstance(x, Run) else [(x.off, g.stop.get(x.off, x.offend))])]


def drop(parts, missing):
    """Take back cuts at places where no line of the source starts."""
    for x in parts:
        if isinstance(x, Run):
            for o in sorted(missing.intersection(x.starts), reverse=True):
                i = x.starts.index(o)
                if o in x.pinned or o in x.walls:
                    x.pinned.add(x.starts[i - 1])
                del x.starts[i]


def block_name(o):
    return "__block_%06X" % canon(o)


def assemble(g, area, bodies):
    """The blocks of an area in the new order. bodies: {region offset: [(offset or None, text)]}, with BLOCK lines. -> [text]"""
    chunks, seen = {}, set()
    now = None
    for r in area[5]:
        if r.off in g.block_starts:
            now = None                                              # its own BLOCK line follows
        else:
            chunks[now].append("%s:" % block_name(r.off))           # ends the scope of @names, as the end of a file does
        for (o, text) in bodies[r.off]:
            if text == BLOCK:
                seen.add(o)
                now = o
                chunks[o] = ["", "%s:" % block_name(o)]
            else:
                chunks[now].append(text)
    parts = g.shuffled[area[0]]
    drop(parts, g.block_starts - seen)
    out = []
    for (a, b) in layout(g, parts, g.shift["shuffle"]):
        if a < b:
            out += ["", "; %06X-%06X" % (canon(a), canon(b - 1) + 1)] + chunks[a]
    return out


def report(g):
    """Lines for shift-report.txt: what was put in another order, by area."""
    out, parted, whole, bytes_moved = [], 0, 0, {}
    for (a, b, cur) in g.pieces:
        if a < M.size and cur != g.p.value(a):
            name = g.p.region_of(a).segment
            bytes_moved[name] = bytes_moved.get(name, 0) + b - a
    for area in g.areas:
        parts = g.shuffled.get(area[0])
        if parts is None:
            continue
        runs = [x for x in parts if isinstance(x, Run)]
        if not runs:
            out.append("  %-10s fixed" % area[0])
            continue
        n, free = sum(len(x.starts) for x in runs), sum(x.movable() for x in runs)
        seq = layout(g, parts, g.shift["shuffle"])
        moved = bytes_moved.get(area[0], 0)
        parted += sum(1 for (_a, b), (c, _d) in zip(seq, seq[1:]) if b != c)
        whole += not moved
        big = max((b - a, a) for x in runs for (a, b) in x.blocks())
        kept = sorted({x.kept for x in runs if x.kept > 1})
        out.append("  %-10s %-11s %d byte(s) moved; %d block(s), %d stay in place; the largest, %d byte(s), at %06X%s" % (
            area[0], "shuffled" if moved else "NOT MOVED", moved, n, n - free, big[0], canon(big[1]),
            "; all by multiples of %s" % ", ".join(map(str, kept)) if kept else ""))
    out.append("shuffle=%d: %d pair(s) of neighbours parted; %d area(s) that are not `fixed` did not move" % (g.shift["shuffle"], parted, whole))
    return out
