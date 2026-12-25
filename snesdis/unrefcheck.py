#!/usr/bin/env python3
"""Labels in movable files that nothing in the database references.

A shifted or modified build moves code and data and rewrites every reference the database knows.
A label that no reference points into is either dead, or reached through an address the database
does not hold (a raw number, a computed base + index, or a reader that runs off the end of the
label before it): then it is a relocation gap. This lists every such label.

    python tools/unrefcheck.py                      # the table, with emulator evidence if present
    python tools/unrefcheck.py --summary            # counts only
    python tools/unrefcheck.py --romread FILE ...   # other ROM-read logs (default: the merged ones)
    python tools/unrefcheck.py --write-allow        # write the list to db/unreferenced.txt
    python tools/unrefcheck.py --prune              # take the lines out of it that no longer hold

tools/lint.py runs the same test (check()) against db/unreferenced.txt, the list of the labels known to
be unreferenced: a warning for any other unreferenced label, a note for a listed one that is referenced
now or no longer exists.

What counts as a reference to label L (span = L up to the next global label or the end of its
file): an operand, jump-table entry, typed pointer table, pointer field (data.auto.txt, seeds, codec
feeds) or operand override (operands.txt / operands.auto.txt) whose target lies in the span, from a
site outside the span. Not checked: cheap locals (@name), labels in `fixed` files (they cannot move),
code labels entered by falling through from the instruction before them (they move with that code),
labels inside a `unit` that has a reference elsewhere (the unit moves as one piece), and interior
labels of a codec range or typed definition whose range is referenced (nothing can be inserted inside
a range; the codec keeps its own layout). Those are counted in the summary.

Evidence columns (from build/emu/coverage, if present): rd = instructions that read the span as data
(merged.romread.tsv legit / merged_forced.romread.tsv forced: `L` / `F`), cdl = bytes of the span the
emulator's own log marks as data (this includes DMA reads, which the trace cannot see) / as code.
"""
import argparse
import bisect
import os
import sys


from snesdis import profile as gameprofile
from snesdis.mapping import M
from snesdis.model.ptrs import romread_lines

ROOT = gameprofile.current().root

COV = os.path.join(ROOT, "build", "emu", "coverage")


def load_program():
    from snesdis import db as dbmod
    from snesdis.trace import run as tracemod
    from snesdis.model import analysis
    os.chdir(ROOT)
    d = dbmod.DB()
    img = tracemod.load_image(d)
    return analysis.Program(img, d)


def rom_off(a24):
    return M.rom_off(a24)


def load_romread(paths, size):
    """-> {pc: [(lo, hi)]} and a per-byte reader count is not kept; spans are queried with readers()."""
    reads = []                     # (lo off, hi off inclusive, pc text, set tag)
    for path, tag in paths:
        if not os.path.exists(path):
            continue
        for line in romread_lines(path):
            if line.startswith("#"):
                continue
            pc, _w, rs = line.rstrip("\n").split("\t")
            for r in rs.split(","):
                a, _, b = r.partition("-")
                reads.append((rom_off(int(a, 16)), rom_off(int(b, 16)), pc, tag))
    reads.sort()
    return reads


def readers(reads, starts, o, e):
    out = {}
    i = bisect.bisect_left(starts, o)
    # ranges starting before o may still reach into [o, e): scan back over a bounded window
    j = i
    while j > 0 and starts[j - 1] > o - 0x10000:
        j -= 1
    for k in range(j, len(reads)):
        lo, hi, pc, tag = reads[k]
        if lo >= e:
            break
        if hi >= o:
            out.setdefault(pc, set()).add(tag)
    return out


ALLOW = "unreferenced.txt"         # in the database directory: the known unreferenced labels


def classify(p):
    """Every global label in a movable ROM file -> (rows, counts, helpers). rows: [(off, end, label,
    why or None, kind, region)], why = None for an unreferenced label; kind = code / typed / table /
    codec / raw."""
    from snesdis.c816 import to_off
    refs = {}
    for t, lst in p.refs.items():
        refs.setdefault(t, []).extend(s for (s, _k) in lst)
    for t, sites in p.override_refs().items():
        refs.setdefault(t, []).extend(sites)
    tgts = sorted(refs)

    ranges = sorted([(d.args["_off"], d.args["_end"], "typed") for d in p.datadefs] +
                    [(o, e, "codec") for (o, e, _a) in p.assets] +
                    [(o, o + (tb.end - tb.start), "table") for o, tb in p.table_at.items()])
    rstarts = [r[0] for r in ranges]

    def range_of(o):
        i = bisect.bisect_right(rstarts, o) - 1
        if i >= 0 and ranges[i][0] <= o < ranges[i][1]:
            return ranges[i]
        return None

    units = []
    for (us, ue, _f, _l) in p.db.units:
        uo = to_off(us)
        if uo is not None:
            units.append((uo, uo + (ue - us)))

    def external_ref(o, e, lo=None, hi=None):
        """A reference into [o, e) from a site outside [lo, hi) (default the same span)."""
        lo = o if lo is None else lo
        hi = e if hi is None else hi
        i = bisect.bisect_left(tgts, o)
        while i < len(tgts) and tgts[i] < e:
            for s in refs[tgts[i]]:
                if not (lo <= s < hi):
                    return True
            i += 1
        return False

    def behind_its_call(o):
        """A table that the routine called in front of it reads (`inlinetable`)"""
        site = p.table_at[o].site if o in p.table_at else None
        ins = p.insn.get(to_off(site)) if site is not None else None
        return ins is not None and ins.op in (0x20, 0x22) and ins.off + ins.ln == o

    glob = sorted(o for o, lb in p.labels.items() if not lb.cheap)
    counts = {}
    rows = []
    for k, o in enumerate(glob):
        if o >= M.size:
            continue                                   # boot program image: checked through its own build
        reg = p.region_of(o)
        if reg is None:
            continue
        e = min(glob[k + 1] if k + 1 < len(glob) else reg.offend, reg.offend)
        lb = p.labels[o]
        why = None
        if getattr(reg, "fixed", False):
            why = "fixed file"
        elif external_ref(o, e):
            why = "referenced"
        elif p.kind[o] == 1 and p.falls_into(o):
            why = "code entered by fall-through"
        elif behind_its_call(o):
            why = "read by the call in front of it"
        else:
            u = next(((a, b) for (a, b) in units if a <= o < b), None)
            r = range_of(o)
            if u is not None and external_ref(u[0], u[1]):
                why = "inside a referenced unit"
            elif r is not None and r[0] != o and external_ref(r[0], r[1]):
                why = "interior of a referenced %s range" % r[2]
        counts[why or "UNREFERENCED"] = counts.get(why or "UNREFERENCED", 0) + 1
        r = range_of(o)
        rows.append((o, e, lb, why, "code" if p.kind[o] == 1 else (r[2] if r else "raw"), reg))
    helpers = {"ranges": ranges, "range_of": range_of, "units": units, "external_ref": external_ref,
               "glob": glob}
    return rows, counts, helpers


def read_allow(path):
    """db/unreferenced.txt -> {address: (kind, name, line)}; a missing file is an empty list."""
    from snesdis import db as dbmod
    out = {}
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            s = line.split("#", 1)[0].split()
            if not s:
                continue
            try:
                a = dbmod.parse_addr(s[0])
            except ValueError:
                continue
            out[a] = (s[1] if len(s) > 1 else "?", s[2] if len(s) > 2 else "?", n)
    return out


def stale(allow, rows):
    """The listed labels that are referenced now, or gone: {address: what is said about it}"""
    from snesdis.c816 import fa, canon
    now = {canon(o): (lb.name, why) for (o, _e, lb, why, _kind, _reg) in rows}
    out = {}
    for a, (_kind, name, _n) in sorted(allow.items()):
        if a not in now:
            out[a] = "%s %s is listed as unreferenced but no label starts there" % (fa(a), name)
        elif now[a][1] is not None:
            out[a] = "%s %s is listed as unreferenced but is %s now" % (fa(a), *now[a])
    return out


def check(p, out_problems, Problem):
    """lint: a warning for an unreferenced label that db/unreferenced.txt does not list, a note for a
    listed label that is referenced now (or gone)."""
    from snesdis.c816 import fa, canon
    path = os.path.join(p.db.dir, ALLOW)
    allow = read_allow(path)
    rows, _counts, _h = classify(p)
    for (o, e, lb, why, kind, reg) in rows:
        a = canon(o)
        if a not in allow and why is None:
            out_problems.append(Problem("warning", lb.file if getattr(lb, "file", None) else None,
                                        getattr(lb, "line", 0) or 0,
                                        "label %s (%s, %s) is referenced by nothing in the database: a relocation "
                                        "gap or dead; give the reference, or list it in db/%s (tools/unrefcheck.py)"
                                        % (lb.name, fa(a), kind, ALLOW)))
    return [(path, allow[a][2], says + ": remove the line (tools/unrefcheck.py --prune)") for a, says in stale(allow, rows).items()]


def prune(p, path):
    """Take the stale lines out of db/unreferenced.txt; every other line stays as it is. -> what is said about each"""
    from snesdis import db as dbmod
    rows, _c, _h = classify(p)
    gone = stale(read_allow(path), rows)
    if gone:
        keep = []
        with open(path, encoding="utf-8", newline="") as f:
            for line in f:
                try:
                    a = dbmod.parse_addr((line.split("#", 1)[0].split() or [""])[0])
                except ValueError:
                    a = None
                if a not in gone:
                    keep.append(line)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write("".join(keep))
    return list(gone.values())


def write_allow(p, path):
    from snesdis.c816 import fa, canon
    rows, _c, _h = classify(p)
    lines = ["# Labels in movable files that nothing in the database references (tools/unrefcheck.py;",
             "# written by its --write-allow). tools/lint.py warns about an unreferenced label that is not",
             "# listed here and prints a note for a listed label that is referenced now. A label belongs",
             "# here only when it is dead or its readers use an address no database form can hold",
             "# (docs/relocation.md); otherwise give it the reference.",
             "# <address> <kind: code / typed / table / codec / raw> <label name (for the reader; the address counts)>"]
    for (o, e, lb, why, kind, reg) in rows:
        if why is None:
            lines.append("%s  %-6s %s" % (fa(canon(o)), kind, lb.name))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return len(lines) - 6


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--summary", action="store_true")
    ap.add_argument("--romread", nargs="*", default=None)
    ap.add_argument("--all", action="store_true", help="also list the excluded labels, with the reason")
    ap.add_argument("--write-allow", action="store_true",
                    help="write the unreferenced labels to db/%s (the list lint checks against)" % ALLOW)
    ap.add_argument("--prune", action="store_true", help="remove the lines of db/%s whose label is referenced now or gone" % ALLOW)
    args = ap.parse_args(argv)

    p = load_program()
    from snesdis.c816 import fa, canon
    if args.prune:
        errors = [x for x in p.db.problems + p.problems if x.sev == "error"]
        if errors:                              # with a line missing, a label may be missing that is there
            print("\n".join(map(str, errors[:20])))
            print("unrefcheck: %d database error(s), nothing removed" % len(errors))
            return 1
        gone = prune(p, os.path.join(p.db.dir, ALLOW))
        for says in gone:
            print("removed: " + says)
        print("unrefcheck: %d line(s) removed from %s" % (len(gone), os.path.join(p.db.dir, ALLOW)))
        return 0
    if args.write_allow:
        n = write_allow(p, os.path.join(p.db.dir, ALLOW))
        print("unrefcheck: %d label(s) written to %s" % (n, os.path.join(p.db.dir, ALLOW)))
        return 0
    lrows, counts, h = classify(p)
    ranges, range_of, units, external_ref, glob = h["ranges"], h["range_of"], h["units"], h["external_ref"], h["glob"]
    reads = []
    paths = [(x, "?") for x in args.romread] if args.romread is not None else [
        (os.path.join(COV, "merged.romread.tsv"), "L"), (os.path.join(COV, "merged_forced.romread.tsv"), "F")]
    reads = load_romread(paths, M.size)
    rds = [r[0] for r in reads]
    cdl_l = cdl_f = None
    if os.path.exists(os.path.join(COV, "merged.cdl")):
        cdl_l = open(os.path.join(COV, "merged.cdl"), "rb").read()
    if os.path.exists(os.path.join(COV, "merged_forced.cdl")):
        cdl_f = open(os.path.join(COV, "merged_forced.cdl"), "rb").read()

    rows = []
    for (o, e, lb, why, what, reg) in lrows:
        if why and not args.all:
            continue
        rd = readers(reads, rds, o, e) if reads else {}
        dl = sum(1 for i in range(o, e) if (cdl_l and cdl_l[i] & 2) or (cdl_f and cdl_f[i] & 2)) if cdl_l else -1
        cl = sum(1 for i in range(o, e) if (cdl_l and cdl_l[i] & 1) or (cdl_f and cdl_f[i] & 1)) if cdl_l else -1
        rdtext = ",".join("%s%s" % (pc, "".join(sorted(t))) for pc, t in sorted(rd.items())[:4])
        if len(rd) > 4:
            rdtext += ",+%d" % (len(rd) - 4)
        rows.append((fa(canon(o)), e - o, lb.name, what, reg.path, dl, cl, rdtext or "-", why or ""))
    # Pieces a data-padded shifted build can separate (`--shift data=N` inserts in front of every jump
    # table, typed definition and codec range that follows data): such a piece needs a reference of
    # its own even when it has no label (a typed definition that continues the one before it).
    pts = sorted(set(o for (o, _e, _k) in ranges if o < M.size and p.region_of(o) is not None
                     and not getattr(p.region_of(o), "fixed", False)
                     and (p.kind[o - 1] == 0 or o == p.region_of(o).off)))
    prow = []
    for k, o in enumerate(pts):
        reg = p.region_of(o)
        e = min(pts[k + 1] if k + 1 < len(pts) else reg.offend, reg.offend)
        nxt = bisect.bisect_right(glob, o)
        if nxt < len(glob) and glob[nxt] < e:
            e = glob[nxt]                       # up to the next label: the label rows cover the rest
        if o in p.labels and not p.labels[o].cheap:
            continue                            # listed (or excluded) above
        if any(a < o < b for (a, b) in units):
            continue                            # nothing is inserted inside a unit
        if external_ref(o, e):
            continue
        r = range_of(o)
        prow.append((fa(canon(o)), e - o, r[2] if r else "?", reg.path))
    counts["unlabelled insertion point, unreferenced"] = len(prow)
    if not args.summary:
        print("%-8s %6s %-42s %-6s %-30s %6s %6s  %s" % ("label", "size", "name", "kind", "file", "cdl-d", "cdl-c", "rd"))
        for row in rows:
            print("%-8s %6d %-42s %-6s %-30s %6d %6d  %s%s" % (row[:8] + ((" [" + row[8] + "]") if row[8] else "",)))
        if prow:
            print("# unlabelled pieces that a data-padded build can move apart from the data before them:")
            for row in prow:
                print("%-8s %6d %-42s %-6s %-30s" % (row[0], row[1], "-", row[2], row[3]))
    for k2 in sorted(counts):
        print("# %-40s %5d" % (k2, counts[k2]))
    return 0
