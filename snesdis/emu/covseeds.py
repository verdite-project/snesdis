"""covseeds.py -- seed lines for code that ran and that the trace has not found.

    python tools/emu/coverage.py seeds            print the lines
    python tools/emu/coverage.py seeds --write    append them to db/seeds.txt

Reads the merged coverage of the original ROM (`coverage.py merge`, the set without forced RAM) and proposes, until
every executed instruction is in the trace:

    tablelen SITE N      a jump table whose targets, as they were jumped to, lie behind the entries the tracer took.
                         N ends the table at the lowest target behind it, at code or at the next table: an
                         estimate, look at it. The comment says how many entries are proved.
    seed ADDR mN xN t1   code that ran, with the widths it had: first the targets of indirect jumps, of calls and
                         of returns to pushed addresses, then what is left

A seed made so is a fact, but it does not say where the address came from. In a moved ROM that place has to be known
too: a `hook`, `immarg`, `ptrfield` or `cop` line that finds the same code is worth more, so look for one first.
"""
import os
import sys

from snesdis.c816 import fa, to_off
from snesdis.emu import coverage
from snesdis.emu.env import M

WIDTHS = {"mx": (0, 0), "mX": (0, 1), "Mx": (1, 0), "MX": (1, 1)}


def widths(rec):
    return sorted(WIDTHS[f] for f in rec.flags if f in WIDTHS)


def table_length(img, t, bank, base, targets, bases):
    """(entries up to the first thing behind the table, entries needed to hold the targets that were seen)."""
    want = set(a & 0xFFFF for a in targets if a >> 16 == bank)
    if not want:
        return 0, 0
    end = min([a for a in want if a > base] + [0x10000])
    n = need = 0
    while base + 2 * n + 1 < end and n < 256:
        o = to_off(bank << 16 | base + 2 * n)
        if o is None or t.kind[o] or t.kind[o + 1] or n and o in bases:
            break
        v = img[o] | img[o + 1] << 8
        if v not in (0, 0xFFFF):
            if to_off(bank << 16 | v) is None:
                break
            if v > base:
                end = min(end, v)
        n += 1
        if v in want:
            want.discard(v)
            need = n
    return n, need


def propose(img, recs, trace):
    """-> [line]. `trace(extra seeds, extra table lengths)` returns a finished Tracer."""
    seeds, limits, why = [], {}, {}
    entry_of = {}                            # address -> (rank, how it was reached)
    for a, r in recs.items():
        op = r.bytes[0][0] if r.bytes else None
        for b in r.ijmp:
            entry_of[b] = min(entry_of.get(b, (9,)), (0, "indirect jump at %s" % fa(a)))
        if op in (0x20, 0x22):
            for b in r.ea:
                b = a & 0xFF0000 | b & 0xFFFF if op == 0x20 else b
                entry_of[b] = min(entry_of.get(b, (9,)), (1, "call at %s" % fa(a)))
        for b in r.rjmp:
            entry_of[b] = min(entry_of.get(b, (9,)), (2, "return at %s" % fa(a)))
    ran = sorted(a for a in recs if to_off(a) is not None and to_off(a) < M.size and widths(recs[a]))
    for _round in range(40):
        t = trace(seeds, limits)
        bases = set(to_off(v[0]) for v in t.tables.values())
        found = False
        for a, r in sorted(recs.items()):
            if not r.ijmp or not r.bytes or r.bytes[0][0] not in (0x7C, 0xFC) or to_off(a) is None or a in limits or to_off(a) in t.table_limit:
                continue
            base = int.from_bytes(r.bytes[0][1:3], "little")
            have = len(t.tables.get(to_off(a), (0, ()))[1])
            n, need = table_length(img, t, a >> 16, base, r.ijmp, bases)
            if t.kind[to_off(a)] == 1 and need > have:
                limits[a], why[a], found = n, "at least %d; the trace took %d" % (need, have), True
        if found:
            continue
        left = [a for a in ran if t.kind[to_off(a)] == 0]
        if not left:
            break
        # one at a time, so that a seed which reaches others makes theirs unnecessary
        new = []
        for a in sorted(left, key=lambda a: (entry_of.get(a, (3,))[0], a)):
            if t.kind[to_off(a)] == 0:
                for (m, x) in widths(recs[a]):
                    t.seed(a, m, x, as_func=a in entry_of)
                    new.append((a, m, x, a in entry_of))
                    why[a] = entry_of.get(a, (3, "ran"))[1]
                t.run()
        seeds += new
    return ["tablelen %s %d   # %s" % (fa(a), n, why[a]) for a, n in sorted(limits.items())] + \
           ["seed %s m%d x%d t1%s   # %s" % (fa(a), 8 if m else 16, 8 if x else 16, "" if entry else " entry", why[a])
            for a, m, x, entry in sorted(seeds)]


def main(argv=None):
    from snesdis import db
    from snesdis.trace import run as trace_run
    argv = sys.argv[1:] if argv is None else argv
    database = db.DB(load_code=False)
    img = trace_run.load_image(database)
    recs = coverage.load().recs
    own = len(database.seeds)

    def trace(seeds, limits):
        del database.seeds[own:]
        database.seeds += [(a, m, x, 1, entry, None, "", 0, 0) for a, m, x, entry in seeds]
        database.tablelen.update(limits)
        return trace_run.run_trace(img, database)[0]
    lines = propose(img, recs, trace)
    for line in lines:
        print(line)
    if "--write" in argv and lines:
        path = os.path.join(database.dir, "seeds.txt")
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write("\n# from the recorded runs (coverage.py seeds): how each place was reached\n" + "\n".join(lines) + "\n")
        print("%d line(s) added to db/seeds.txt; next: tools/dis/trace.py --set-run" % len(lines))
    return 0
