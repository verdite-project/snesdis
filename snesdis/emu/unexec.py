"""unexec.py -- database routines by executed / never-executed code bytes (from the merged coverage).

    python tools/emu/unexec.py [--module M,...] [--tier 2,3] [--min 1] [--top 60] [--legit]
                               [--ranges]      (tier-2/3 code ranges never executed, one per line)

Reads the merged coverage (<NAME>_COV_MERGED_DIR or build/emu/coverage; legit + forced unless
--legit) and the database code map (via dbreport.Static). A "routine" is the code from one
routine/entry label to the next label or the end of its code range.
"""
import argparse
import bisect
import os
import sys



def main(argv=None):
    import numpy as np
    from snesdis.emu import coverage
    from snesdis.emu import dbreport
    from snesdis.emu.env import M
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--module", default="")
    ap.add_argument("--tier", default="1,2,3")
    ap.add_argument("--min", type=int, default=1)
    ap.add_argument("--top", type=int, default=60)
    ap.add_argument("--legit", action="store_true")
    ap.add_argument("--ranges", action="store_true")
    args = ap.parse_args(argv)
    S = dbreport.Static()
    paths = [coverage.MERGED] + ([] if args.legit else [coverage.MERGED_FORCED])
    ex = dbreport.executed_map(coverage.load(*[p for p in paths if os.path.exists(p)]))
    mods = set(m for m in args.module.split(",") if m)
    tiers = set(int(t) for t in args.tier.split(","))
    def kind(a):
        lab = S.labels.get(a)
        lab = lab[0] if isinstance(lab, list) and lab else lab
        return getattr(lab, "kind", "")
    labs = sorted((M.rom_off(a), a) for a in S.labels
                  if M.rom_off(a) is not None and kind(a) in ("routine", "entry"))
    lab_offs = [o for o, _ in labs]
    rows = []
    for lo, hi, m, x, t, mod in S.ranges:
        if mods and mod not in mods or t not in tiers:
            continue
        if args.ranges:
            n = int((ex[lo:hi] != 0).sum())
            if n == 0:
                j = bisect.bisect_right(lab_offs, lo) - 1
                own = S.label_at(M.canon(lo)) or ((S.label_at(labs[j][1]) + "+") if j >= 0 else "")
                print("%s-%s t%d %-11s %5d %s" % (dbreport.fa(M.canon(lo)), dbreport.fa(M.canon(hi - 1)), t, mod, hi - lo, own))
            continue
        # split at labels
        i = bisect.bisect_left(lab_offs, lo)
        cuts = [lo] + [o for o in lab_offs[i:bisect.bisect_left(lab_offs, hi)] if o > lo] + [hi]
        for a, b in zip(cuts, cuts[1:]):
            n = b - a
            e = int((ex[a:b] != 0).sum())
            name = S.label_at(M.canon(a))
            if not name:
                j = bisect.bisect_right(lab_offs, a) - 1
                name = (S.label_at(labs[j][1]) + "+") if j >= 0 else "?"
            rows.append((n - e, n, e, a, t, mod, name))
    if args.ranges:
        return
    rows.sort(reverse=True)
    tot = sum(r[1] for r in rows)
    une = sum(r[0] for r in rows)
    print("%d code bytes, %d never executed (%.1f%%)" % (tot, une, 100.0 * une / max(tot, 1)))
    for un, n, e, a, t, mod, name in rows[:args.top]:
        if un < args.min:
            break
        print("%s %5d/%5d t%d %-11s %s" % (dbreport.fa(M.canon(a)), un, n, t, mod, name))
