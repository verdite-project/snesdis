"""dbreport.py -- compare runtime coverage with the current database code map.

    python tools/emu/coverage.py report [--out DIR] [--findings FILE] [--reach FILE]
    python tools/emu/dbreport.py        (same)

Reads the code map from db/modules/*/code.txt through toolkit/snesdis/db.py (tiers, M/X per
range, jump tables), the legitimate-state coverage build/emu/coverage/merged.cov.tsv and the
forced-state coverage merged_forced.cov.tsv (see docs/emulator.md), and writes:

    DIR/dbreport.txt     per module: static code bytes by tier, executed (legit / legit+forced),
                         and summaries of every finding below
    DIR/dbfindings.tsv   one finding per line: kind, canonical address, set, detail
    DIR/entries.tsv      D / DB / M / X observed at every executed routine entry (call and
                         indirect-jump targets, database routine labels)
    FILE (--findings)    the findings document in markdown (for example
                         build/emu/coverage/findings.md); --reach FILE is a
                         markdown fragment (written by the batch summaries) inserted into it

DIR defaults to build/emu/coverage. Finding kinds:

    notcode      executed ROM instruction start on bytes the database does not mark as code
    misaligned   executed instruction start inside a database instruction (operand byte)
    flags        executed with M/X other than the database's state for that instruction
                 (`len` = the instruction length depends on the differing flag)
    dataread     database code bytes read as data (memory operand, or DMA/block move per
                 the emulator's code/data log) and never executed: rejection candidates
    ijmp         target of an indirect jump/call, with the entry M/X, D, DB seen there
    rjmp         RTS/RTL used as a jump
    confirm      heuristic (tier 2/3) database range with executed bytes

On an SA-1 cartridge both processors count. A finding that only the SA-1 or both of them made says so at its end, an entry
of the SA-1 has `sa1` in the column `how`, and one more section and file say which processor ran what:

    DIR/cpu.tsv          first address, last address, main / SA-1 / both, instructions
"""
import bisect
import collections
import os
import sys

import numpy as np

from snesdis import cli
from snesdis.emu import coverage
from snesdis.emu.coverage import canon
from snesdis.emu.env import M, P

M_IMM = {0x09, 0x29, 0x49, 0x69, 0x89, 0xA9, 0xC9, 0xE9}
X_IMM = {0xA0, 0xA2, 0xC0, 0xE0}
IJ_NAMES = {0x6C: "JMP (a)", 0x7C: "JMP (a,X)", 0xDC: "JML [a]", 0xFC: "JSR (a,X)"}


SECOND = 1 << 24                                     # in the key of a record: the SA-1 made it


def rom_offset(a):
    return coverage.rom_offset(a & 0xFFFFFF)


def records(cov):
    """{address: Seen}, those of the SA-1 with SECOND in the address"""
    if cov.sa1 is None:
        return cov.recs
    return {**cov.recs, **{a | SECOND: r for a, r in cov.sa1.recs.items()}}


def rows(cov):
    return cov.acc.rows + (cov.sa1.acc.rows if cov.sa1 else 0)


def romread(cov):
    return np.concatenate((cov.acc.romread, cov.sa1.acc.romread)) if cov.sa1 else cov.acc.romread


def who(keys):
    """The end of a line about what these records did."""
    n = len({a & SECOND for a in keys})
    return "" if not any(a & SECOND for a in keys) else " (SA-1)" if n == 1 else " (both processors)"


def _ranges(sorted_ints, gap=1):
    out = []
    start = prev = None
    for v in sorted_ints:
        if start is None:
            start = prev = v
        elif v - prev <= gap:
            prev = v
        else:
            out.append((start, prev))
            start = prev = v
    if start is not None:
        out.append((start, prev))
    return out


def fa(a):
    return "%02X:%04X" % (a >> 16, a & 0xFFFF)


def mxs(m, x):
    return ("M" if m else "m") + ("X" if x else "x")


def _obs_states(r):
    out = set()
    for f in r.flags:
        out.add((1, 1) if f == "E" else (1 if f[0] == "M" else 0, 1 if f[1] == "X" else 0))
    return out


class Static:
    """Instruction-level view of the database code map (ROM only; the RAM program apart)."""

    def __init__(self):
        from snesdis import db as dbmod
        from snesdis.c816 import oplen
        self.db = d = dbmod.DB()
        rom = P.read_rom()
        self.rom = rom
        self.tier = np.zeros(M.size, dtype=np.uint8)          # tier of the code byte, 0 = not code
        self.start = np.zeros(M.size, dtype=np.uint8)         # 1 + (m << 1 | x) at instruction starts
        self.mod = {}                                           # module name per code range
        self.ranges = []                                        # (off_lo, off_hi_excl, m, x, tier, module)
        self.ram_code = []                                      # (start, end, tier, module) in $7E/$7F
        for c in d.code:
            b = c.start >> 16
            if b in (0x7E, 0x7F):
                self.ram_code.append((c.start, c.end, c.tier, c.module))
                continue
            lo = rom_offset(c.start)
            hi = lo + (c.end - c.start)
            self.ranges.append((lo, hi, c.m, c.x, c.tier, c.module))
            m, x = c.m, c.x
            o = lo
            while o < hi:
                op = rom[o]
                self.start[o] = 1 + (m << 1 | x)
                ln = oplen(op, m, x)
                self.tier[o:min(o + ln, hi)] = c.tier
                if op == 0xC2:
                    v = rom[o + 1]
                    if v & 0x20:
                        m = 0
                    if v & 0x10:
                        x = 0
                elif op == 0xE2:
                    v = rom[o + 1]
                    if v & 0x20:
                        m = 1
                    if v & 0x10:
                        x = 1
                o += ln
        self.ranges.sort()
        self._rstarts = [r[0] for r in self.ranges]
        # module of every ROM offset (modules.txt regions)
        self.regions = [(rom_offset(r.start) if (r.start >> 16) not in (0x7E, 0x7F) else None, r) for r in d.regions]
        self.labels = d.labels

    def range_at(self, off):
        i = bisect.bisect_right(self._rstarts, off) - 1
        if i >= 0 and self.ranges[i][0] <= off < self.ranges[i][1]:
            return self.ranges[i]
        return None

    def module_of(self, off):
        m = self.db.module_at(canon(off))
        return m or "?"

    def label_at(self, addr):
        lab = self.labels.get(addr)
        if lab is None:
            return ""
        return lab.name if hasattr(lab, "name") else (lab[0].name if isinstance(lab, list) and lab else "")


def executed_map(cov):
    """uint8[ROM size]: 1 instruction start, 2 operand byte."""
    k = np.zeros(M.size, dtype=np.uint8)
    for a, r in records(cov).items():
        o = rom_offset(a)
        if o is None or not r.bytes:
            continue
        n = max(len(b) for b in r.bytes)
        k[o + 1:o + n] = np.where(k[o + 1:o + n] == 0, 2, k[o + 1:o + n])
        k[o] = 1
    return k


def romread_map(cov):
    """bool[ROM size] of bytes read through a memory operand, and {offset: [reader pcs]} lazily."""
    rr = romread(cov)
    m = np.zeros(M.size, dtype=bool)
    if rr.size:
        off = (rr >> np.uint64(26)).astype(np.int64)
        w = ((rr >> np.uint64(24)) & np.uint64(3)).astype(np.int64)
        m[off] = True
        two = off[w == 2] + 1
        m[two[two < M.size]] = True
    return m


def readers_of(cov, lo, hi):
    rr = romread(cov)
    if not rr.size:
        return []
    off = (rr >> np.uint64(26)).astype(np.int64)
    sel = (off >= lo) & (off <= hi)
    return sorted(set((rr[sel] & np.uint64(0xFFFFFF)).tolist()))


def load_cdl(path):
    if os.path.exists(path):
        return np.fromfile(path, dtype=np.uint8)
    return np.zeros(M.size, dtype=np.uint8)


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("--out", metavar="DIR", default=coverage.COV_DIR)
    ap.add_argument("--findings", metavar="FILE", help="write the findings as a markdown document")
    ap.add_argument("--reach", metavar="FILE", help="a markdown fragment to put into it")
    args = ap.parse_args(argv)
    out_dir, findings_doc, reach = args.out, args.findings, args.reach
    os.makedirs(out_dir, exist_ok=True)
    S = Static()
    legit = coverage.load(coverage.MERGED)
    both = coverage.load(*[p for p in (coverage.MERGED, coverage.MERGED_FORCED) if os.path.exists(p)])
    exL = executed_map(legit)
    exA = executed_map(both)
    readA = romread_map(both)
    cdlA = load_cdl(os.path.splitext(os.path.splitext(coverage.MERGED)[0])[0] + ".cdl") | \
        load_cdl(os.path.splitext(os.path.splitext(coverage.MERGED_FORCED)[0])[0] + ".cdl")
    lines, findings, md = [], [], []

    def P(s=""):
        lines.append(s)

    def setof(a_off):
        return "L" if exL[a_off] else "F"

    # ---------------------------------------------------------------- per module
    mods = []
    for r in S.db.regions:
        if r.module not in mods:
            mods.append(r.module)
    stat = {m: [0, 0, 0, 0] for m in mods}
    exl = {m: [0, 0, 0, 0] for m in mods}
    exa = {m: [0, 0, 0, 0] for m in mods}
    notcode_bytes = {m: [0, 0] for m in mods}
    for lo, hi, mm, xx, t, mod in S.ranges:
        n = hi - lo
        stat.setdefault(mod, [0, 0, 0, 0])[t] += n
        exl.setdefault(mod, [0, 0, 0, 0])[t] += int((exL[lo:hi] != 0).sum())
        exa.setdefault(mod, [0, 0, 0, 0])[t] += int((exA[lo:hi] != 0).sum())
    nc = (exA != 0) & (S.tier == 0)
    for o in np.flatnonzero(nc).tolist():
        md_ = S.module_of(o)
        notcode_bytes.setdefault(md_, [0, 0])[0 if exL[o] else 1] += 1
    P("Runtime coverage vs the database code map (db/modules/*/code.txt)")
    P("  legit set:  %s  (%d trace rows, %d executed addresses)" % (os.path.basename(coverage.MERGED), rows(legit), len(records(legit))))
    if os.path.exists(coverage.MERGED_FORCED):
        f_ = coverage.load(coverage.MERGED_FORCED)
        P("  forced set: %s  (%d trace rows, %d executed addresses)" % (os.path.basename(coverage.MERGED_FORCED), rows(f_), len(records(f_))))
    P()
    P("== code bytes per module: database (by tier) vs executed (L = legit set, A = legit+forced) ==")
    hdr = "%-11s %7s %7s %6s %6s | %7s %5s | %7s %5s | t1 L%%  t2 L/A    t3 L/A    | exec-not-code L/F"
    P(hdr % ("module", "static", "t1", "t2", "t3", "exec L", "%", "exec A", "%"))
    tot = [[0] * 4 for _ in range(3)]
    tnc = [0, 0]
    mdrows = []
    for m in mods:
        s, l_, a_ = stat.get(m, [0] * 4), exl.get(m, [0] * 4), exa.get(m, [0] * 4)
        ss, ll, aa = sum(s), sum(l_), sum(a_)
        ncb = notcode_bytes.get(m, [0, 0])
        if not ss and not sum(ncb):
            continue
        pc = lambda a, b: ("%5.1f" % (100.0 * a / b)) if b else "    -"
        row = "%-11s %7d %7d %6d %6d | %7d %s | %7d %s | %s  %5d/%-5d %4d/%-4d | %d/%d" % (
            m, ss, s[1], s[2], s[3], ll, pc(ll, ss), aa, pc(aa, ss), pc(l_[1], s[1]), l_[2], a_[2], l_[3], a_[3], ncb[0], ncb[1])
        P(row)
        mdrows.append((m, ss, s[1], s[2], s[3], ll, aa, l_[1], l_[2], a_[2], l_[3], a_[3], ncb[0], ncb[1]))
        for i in range(4):
            tot[0][i] += s[i]
            tot[1][i] += l_[i]
            tot[2][i] += a_[i]
        tnc[0] += ncb[0]
        tnc[1] += ncb[1]
    ss, ll, aa = sum(tot[0]), sum(tot[1]), sum(tot[2])
    P("%-11s %7d %7d %6d %6d | %7d %5.1f | %7d %5.1f |       %5d/%-5d %4d/%-4d | %d/%d" % (
        "all", ss, tot[0][1], tot[0][2], tot[0][3], ll, 100.0 * ll / ss, aa, 100.0 * aa / ss,
        tot[1][2], tot[2][2], tot[1][3], tot[2][3], tnc[0], tnc[1]))
    P()

    if both.sa1:
        parts = coverage.processors(both)
        with open(os.path.join(out_dir, "cpu.tsv"), "w", encoding="utf-8", newline="\n") as f:
            f.write("#first\tlast\tprocessor\tinstructions\n")
            f.writelines("%06X\t%06X\t%s\t%d\n" % p for p in parts)
        per = {m: collections.Counter() for m in mods}
        for lo, _hi, cpu, n in parts:
            per.setdefault(S.module_of(coverage.rom_offset(lo)), collections.Counter())[cpu] += n
        P("== which processor ran it: instructions (ranges in cpu.tsv) ==")
        P("%-11s %7s %7s %7s" % ("module", "main", "SA-1", "both"))
        for m, c in per.items():
            if c:
                P("%-11s %7d %7d %7d" % (m, c["main"], c["SA-1"], c["both"]))
        P()

    # ---------------------------------------------------------------- confirmations (t2/t3 ranges executed)
    conf = []
    for lo, hi, mm, xx, t, mod in S.ranges:
        if t >= 2:
            e = int((exA[lo:hi] != 0).sum())
            if e:
                el = int((exL[lo:hi] != 0).sum())
                conf.append((lo, hi, t, mod, e, el))
                findings.append(("confirm", canon(lo), "L" if el else "F",
                                 "t%d %s-%s %d of %d bytes executed (legit %d)" % (t, fa(canon(lo)), fa(canon(hi - 1)), e, hi - lo, el)))

    # ---------------------------------------------------------------- executed instructions vs database
    recs = records(both)
    by_off = {}
    for a in recs:
        o = rom_offset(a)
        if o is not None:
            by_off.setdefault(o, []).append(a)
    notcode, misal, flagdiff = [], [], []
    for off in sorted(by_off):
        if S.tier[off] == 0:
            notcode.append(off)
            continue
        st = S.start[off]
        if st == 0:
            misal.append(off)
            continue
        dbs = ((st - 1) >> 1, (st - 1) & 1)
        obs = set()
        for a in by_off[off]:
            obs |= _obs_states(recs[a])
        if obs != {dbs}:
            r = recs[by_off[off][0]]
            op = r.bytes[0][0] if r.bytes else -1
            allst = obs | {dbs}
            dep = (op in M_IMM and len({m for m, _ in allst}) > 1) or (op in X_IMM and len({x for _, x in allst}) > 1)
            flagdiff.append((off, obs, dbs, dep, dbs in obs))
    P("== executed ROM instructions vs the database ==")
    P("instruction starts executed in ROM: %d" % len(by_off))
    P("  on bytes not marked as code:        %d instructions" % len(notcode))
    P("  inside a database instruction:      %d instructions" % len(misal))
    P("  M/X differs from the database:      %d instructions (database state never seen: %d; length depends: %d)" % (
        len(flagdiff), sum(1 for f in flagdiff if not f[4]), sum(1 for f in flagdiff if f[3])))
    P()
    nc_ranges = []
    for lo, hi in _ranges(notcode, gap=4):
        offs = [o for o in notcode if lo <= o <= hi]
        n = len(offs)
        end = max(o + max(len(b) for a in by_off[o] for b in recs[a].bytes) for o in offs) - 1
        sets = "".join(sorted({setof(o) for o in offs}))
        fl = sorted({f for o in offs for a in by_off[o] for f in recs[a].flags})
        runb = sorted({a >> 16 & 0xFF for o in offs for a in by_off[o]})
        cpu = who([a for o in offs for a in by_off[o]])
        nc_ranges.append((lo, end, n, sets, fl, runb, cpu))
        findings.append(("notcode", canon(lo), sets, "to %s, %d instructions, flags %s, run bank %s, module %s%s" % (
            fa(canon(end)), n, ",".join(fl), ",".join("%02X" % b for b in runb), S.module_of(lo), cpu)))
    P("-- executed, not code in the database (%d ranges) --" % len(nc_ranges))
    for lo, end, n, sets, fl, runb, cpu in nc_ranges:
        P("  %s-%s %4d instr  set %s  %s  run %s  %s%s" % (fa(canon(lo)), fa(canon(end)), n, sets, ",".join(fl),
                                                       ",".join("%02X" % b for b in runb), S.module_of(lo), cpu))
    P()
    for o in misal:
        r = recs[by_off[o][0]]
        findings.append(("misaligned", canon(o), setof(o), "bytes %s flags %s%s" % (
            "|".join(b.hex().upper() for b in r.bytes), ",".join(sorted(r.flags)), who(by_off[o]))))
    P("-- instruction starts inside a database instruction --")
    for lo, hi in _ranges(misal, gap=4):
        P("  %s-%s %d" % (fa(canon(lo)), fa(canon(hi)), sum(1 for o in misal if lo <= o <= hi)))
    P()
    for off, obs, dbs, dep, seen in flagdiff:
        findings.append(("flags", canon(off), setof(off), "observed %s database %s%s%s%s" % (
            ",".join(mxs(*s) for s in sorted(obs)), mxs(*dbs), "" if seen else " NEVER-SEEN", " len" if dep else "", who(by_off[off]))))
    P("-- M/X differs (length-dependent or database state never seen; all in dbfindings.tsv) --")
    for off, obs, dbs, dep, seen in flagdiff:
        if dep or not seen:
            P("  %s observed %-14s database %s%s%s" % (fa(canon(off)), ",".join(mxs(*s) for s in sorted(obs)), mxs(*dbs),
                                                      "" if seen else "  never-seen", "  len" if dep else ""))
    P()

    # ---------------------------------------------------------------- database code read as data
    dr = (S.tier != 0) & (exA == 0) & (readA | ((cdlA & 2) != 0))
    dr_ranges = []
    for lo, hi in _ranges(np.flatnonzero(dr).tolist(), gap=2):
        rng = S.range_at(lo)
        t = rng[4] if rng else 0
        via = "operand" if readA[lo:hi + 1].any() else "dma"
        rd = readers_of(both, lo, hi)[:6]
        # how much of the database range around it ever executed
        r_ex = int((exA[rng[0]:rng[1]] != 0).sum()) if rng else 0
        dr_ranges.append((lo, hi, t, via, rd, S.module_of(lo), r_ex, rng))
        findings.append(("dataread", canon(lo), "A", "to %s, t%d, %s, readers %s, db range %s executed %d bytes" % (
            fa(canon(hi)), t, via, ",".join("%06X" % v for v in rd) or "-",
            ("%s-%s" % (fa(canon(rng[0])), fa(canon(rng[1] - 1)))) if rng else "-", r_ex)))
    P("-- database code read as data and never executed (%d ranges, %d bytes) --" % (len(dr_ranges), int(dr.sum())))
    for lo, hi, t, via, rd, mod, r_ex, rng in dr_ranges:
        P("  %s-%s t%d %-7s %-10s readers %s%s" % (fa(canon(lo)), fa(canon(hi)), t, via, mod,
                                                 ",".join("%06X" % v for v in rd) or "-",
                                                 "" if r_ex else "  (range never executed)"))
    P()

    # ---------------------------------------------------------------- indirect jumps
    ij = []
    for a, r in sorted(recs.items()):
        if not r.ijmp or not r.bytes:
            continue
        op = r.bytes[0][0]
        operand = int.from_bytes(r.bytes[0][1:3], "little") if len(r.bytes[0]) >= 3 else None
        for t in r.ijmp:
            tr = recs.get(t | a & SECOND)
            to = rom_offset(t)
            dbt = ("t%d" % S.tier[to] if S.start[to] else ("in-instr" if S.tier[to] else "not-code")) if to is not None else "ram"
            fl = ",".join(sorted(tr.flags)) if tr else "-"
            dd = coverage._list_text(tr.d, tr.d_more, 4) if tr else "-"
            dbb = coverage._list_text(tr.db, tr.db_more, 2) if tr else "-"
            ij.append((a, op, operand, t, dbt, fl, dd, dbb))
            ao = rom_offset(a)
            findings.append(("ijmp", a & 0xFFFFFF, setof(ao) if ao is not None else "?", "%s $%04X -> %06X db %s entry %s D %s DB %s%s" % (
                IJ_NAMES.get(op, "%02X" % op), operand or 0, t, dbt, fl, dd, dbb, who([a]))))
    P("== indirect jumps and calls: %d sites, %d site/target pairs ==" % (len({x[0] for x in ij}), len(ij)))
    seeds = [x for x in ij if x[4] not in ("t1",)]
    P("targets that are not a tier-1 database instruction start: %d" % len(seeds))
    for x in seeds:
        P("  %06X  from %06X %s $%04X  db %s  entry %s  D %s  DB %s%s" % (x[3], x[0] & 0xFFFFFF, IJ_NAMES.get(x[1], "%02X" % x[1]), x[2] or 0, x[4], x[5], x[6], x[7], who([x[0]])))
    P()
    rj = [(a, r) for a, r in sorted(recs.items()) if r.rjmp]
    for a, r in rj:
        findings.append(("rjmp", a & 0xFFFFFF, "?", "targets " + ",".join("%06X" % t for t in r.rjmp) + who([a])))

    # ---------------------------------------------------------------- routine entries: D / DB
    entries = {}
    for a, r in recs.items():
        if not r.bytes:
            continue
        op = r.bytes[0][0]
        if op in (0x20, 0x22, 0xFC):
            for t in (r.ijmp if op == 0xFC else r.ea):
                if op == 0x20:
                    t = (a & 0xFF0000) | (t & 0xFFFF)
                entries.setdefault(t | a & SECOND, set()).add("call")
        if r.ijmp and op != 0xFC:
            for t in r.ijmp:
                entries.setdefault(t | a & SECOND, set()).add("ijmp")
    for lab_addr, lab in S.labels.items():
        kind = getattr(lab, "kind", None)
        if kind == "routine":
            o = rom_offset(lab_addr) if (lab_addr >> 16) not in (0x7E, 0x7F) else None
            hits = both.at_rom(o) if o is not None else ([recs[lab_addr]] if lab_addr in recs else [])
            for h in hits:
                entries.setdefault(h.addr | (SECOND if h.sa1 else 0), set()).add("label")
    erows = []
    for t in sorted(entries):
        r = recs.get(t)
        if r is None:
            continue
        how = ",".join(sorted(entries[t])) + (",sa1" if t & SECOND else "")
        t &= 0xFFFFFF
        o = rom_offset(t)
        canon_a = canon(o) if o is not None else t
        name = ""
        lab = S.labels.get(canon_a) or S.labels.get(t)
        if lab is not None:
            name = getattr(lab, "name", "")
        mod = S.module_of(o) if o is not None else "ram"
        erows.append((canon_a, t, mod, name, how, ",".join(sorted(r.flags)),
                      coverage._list_text(r.d, r.d_more, 4), coverage._list_text(r.db, r.db_more, 2), r.count))
    with open(os.path.join(out_dir, "entries.tsv"), "w", encoding="utf-8", newline="\n") as f:
        f.write("#canonical\trun\tmodule\tname\thow\tflags\td\tdb\tcount\n")
        for e in erows:
            f.write("%06X\t%06X\t%s\t%s\t%s\t%s\t%s\t%s\t%d\n" % e)
    constD = sum(1 for e in erows if "," not in e[6] and ">" not in e[6])
    constDB = sum(1 for e in erows if "," not in e[7] and ">" not in e[7])
    P("== routine entries executed: %d (constant D at %d, constant DB at %d) -> entries.tsv ==" % (len(erows), constD, constDB))
    P()

    text = "\n".join(lines) + "\n"
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "dbreport.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    with open(os.path.join(out_dir, "dbfindings.tsv"), "w", encoding="utf-8", newline="\n") as f:
        f.write("#kind\taddr\tset\tdetail\n")
        for k, a, s_, d in findings:
            f.write("%s\t%06X\t%s\t%s\n" % (k, a, s_, d))
    sys.stdout.write(text)
    if findings_doc:
        write_findings(findings_doc, reach, S, mdrows, tot, tnc, conf, nc_ranges, misal, flagdiff, dr_ranges, ij, rj, erows,
                      legit, both)
    return 0


def write_findings(path, reach, S, mdrows, tot, tnc, conf, nc_ranges, misal, flagdiff, dr_ranges, ij, rj, erows, legit, both):
    L = []
    A = L.append
    A("# Coverage findings: what the runtime says about the code map")
    A("")
    A("Generated by `python tools/emu/coverage.py report --findings %s` from" % path.replace(os.sep, "/"))
    A("`build/emu/coverage/merged.cov.tsv` (legitimate states: the game's own code started by its own")
    A("mechanisms, see `docs/emulator.md`, \"Coverage\") and `merged_forced.cov.tsv` (runs")
    A("from states poked beyond that: party, inventory, spells, flags), against the database code map")
    A("(`db/modules/*/code.txt`) as it was when generated. Addresses are canonical (`C0:xxxx`) unless")
    A("called *run* addresses. Set column: `L` = seen in a legitimate-state run, `F` = only in forced runs.")
    A("Full lists: `build/emu/coverage/dbfindings.tsv` and `entries.tsv` (regenerate with the command above).")
    A("")
    A("Coverage: legit %d trace rows, %d executed addresses; legit+forced %d rows, %d addresses." % (
        rows(legit), len(records(legit)), rows(both), len(records(both))))
    A("")
    if reach and os.path.exists(reach):
        A(open(reach, encoding="utf-8").read().rstrip())
        A("")
    A("## Code bytes per module")
    A("")
    A("Database code bytes by tier and how many executed (L = legitimate set, A = legit + forced).")
    A("`not code` = executed instruction bytes the database does not mark as code (L/F).")
    A("")
    A("| Module | Static | t1 | t2 | t3 | Exec L | % | Exec A | % | t1 exec L | t2 exec L/A | t3 exec L/A | not code L/F |")
    A("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    pc = lambda a, b: ("%.1f" % (100.0 * a / b)) if b else "-"
    for (m, ss, s1, s2, s3, ll, aa, l1, l2, a2, l3, a3, n0, n1) in mdrows:
        A("| `%s` | %d | %d | %d | %d | %d | %s | %d | %s | %d | %d / %d | %d / %d | %d / %d |" % (
            m, ss, s1, s2, s3, ll, pc(ll, ss), aa, pc(aa, ss), l1, l2, a2, l3, a3, n0, n1))
    ss, ll, aa = sum(tot[0]), sum(tot[1]), sum(tot[2])
    A("| **all** | %d | %d | %d | %d | %d | %s | %d | %s | %d | %d / %d | %d / %d | %d / %d |" % (
        ss, tot[0][1], tot[0][2], tot[0][3], ll, pc(ll, ss), aa, pc(aa, ss), tot[1][1], tot[1][2], tot[2][2], tot[1][3], tot[2][3],
        tnc[0], tnc[1]))
    A("")
    A("## Heuristic (tier 2/3) code confirmed by execution")
    A("")
    A("Database ranges of tier 2 or 3 with executed bytes: %d ranges, %d bytes executed (%d in legitimate runs)." % (
        len(conf), sum(c[4] for c in conf), sum(c[5] for c in conf)))
    A("Range, tier, module, bytes executed / range size, set.")
    A("")
    A("```")
    for lo, hi, t, mod, e, el in conf:
        A("%s-%s t%d %-10s %5d/%-5d %s" % (fa(canon(lo)), fa(canon(hi - 1)), t, mod, e, hi - lo, "L" if el else "F"))
    A("```")
    A("")
    A("## Executed ROM code the database does not mark as code")
    A("")
    A("%d ranges of executed instruction starts (gap <= 4 bytes merged). Range (to the last byte of the last" % len(nc_ranges))
    A("instruction), instructions, set, observed M/X/E, run bank, module. Each start is a tracer seed with")
    A("the listed flags.")
    A("")
    A("```")
    for lo, end, n, sets, fl, runb, cpu in nc_ranges:
        A("%s-%s %4d %-2s %-12s run %-6s %s%s" % (fa(canon(lo)), fa(canon(end)), n, sets, ",".join(fl),
                                              ",".join("%02X" % b for b in runb), S.module_of(lo), cpu))
    A("```")
    A("")
    A("Instruction starts inside a database instruction (the database decodes these bytes as an operand): %d." % len(misal))
    if misal:
        A("")
        A("```")
        for lo, hi in _ranges(misal, gap=4):
            A("%s-%s %d" % (fa(canon(lo)), fa(canon(hi)), sum(1 for o in misal if lo <= o <= hi)))
        A("```")
    A("")
    A("## Instructions whose observed M/X differs from the database")
    A("")
    A("%d instructions. `never-seen` = the database's state was never observed there; `len` = the" % len(flagdiff))
    A("instruction's length depends on the differing flag (an immediate operand), so the database")
    A("decodes it wrongly in the observed state. Interrupt entries see every state of the interrupted code.")
    A("")
    A("Consecutive instructions (gap <= 8 bytes) with the same observation are given as one range:")
    A("first instruction - last instruction, count, observed states, database state.")
    A("")
    A("```")
    grp = []
    for off, obs, dbs, dep, seen in flagdiff:
        sig = (tuple(sorted(obs)), dbs, dep, seen)
        if grp and grp[-1][2] == sig and off - grp[-1][1] <= 8:
            grp[-1][1] = off
            grp[-1][3] += 1
        else:
            grp.append([off, off, sig, 1])
    for lo, hi, (obs, dbs, dep, seen), n in grp:
        A("%s-%s %4d observed %-14s database %s%s%s" % (fa(canon(lo)), fa(canon(hi)), n, ",".join(mxs(*s) for s in obs),
                                                     mxs(*dbs), "" if seen else " never-seen", " len" if dep else ""))
    A("```")
    A("")
    A("## Database code reached only as data (rejection candidates)")
    A("")
    A("Database code bytes that some instruction read through a memory operand (`operand`), or that")
    A("the emulator's code/data log saw read by DMA or a block move (`dma`), and that never executed.")
    A("`range never executed` = no byte of the enclosing database code range ran.")
    A("Range, tier, how, module, first readers (run addresses).")
    A("")
    A("```")
    for lo, hi, t, via, rd, mod, r_ex, rng in dr_ranges:
        A("%s-%s t%d %-7s %-10s %s%s" % (fa(canon(lo)), fa(canon(hi)), t, via, mod,
                                        ",".join("%06X" % v for v in rd) or "-", "" if r_ex else "  range never executed"))
    A("```")
    A("")
    A("## Indirect jump and call targets (tracer seeds)")
    A("")
    A("Every observed target of `JMP (a)`, `JMP (a,X)`, `JML [a]`, `JSR (a,X)`: site (run address),")
    A("instruction and operand, target (run address), what the database has at the target (`t1`-`t3`")
    A("instruction start, `in-instr`, `not-code`, `ram`), entry M/X/E, D and DB observed at the target.")
    A("Targets that are not tier 1 are the seeds the tracer lacks.")
    A("")
    A("```")
    for a, op, operand, t, dbt, fl, dd, dbb in ij:
        A("%06X %-9s $%04X -> %06X %-8s %-10s D %-14s DB %s%s" % (a & 0xFFFFFF, IJ_NAMES.get(op, "%02X" % op), operand or 0, t, dbt, fl, dd, dbb, who([a])))
    A("```")
    A("")
    A("RTS/RTL used as jumps (%d sites):" % len(rj))
    A("")
    A("```")
    for a, r in rj:
        A("%06X %s -> %s" % (a & 0xFFFFFF, "RTL" if r.bytes and r.bytes[0][0] == 0x6B else "RTS", ",".join("%06X" % t for t in r.rjmp[:24]) +
                           (" ..." if len(r.rjmp) > 24 else "")))
    A("```")
    A("")
    A("## D and DB at routine entries")
    A("")
    cd = [e for e in erows if "," not in e[6] and ">" not in e[6] and "," not in e[7] and ">" not in e[7]]
    A("Executed routine entries (call targets, indirect-jump targets, database routine labels): %d." % len(erows))
    A("Entries with one constant D and one constant DB over all runs: %d, listed here (canonical, run" % len(cd))
    A("address, module, flags, D, DB, times entered). The rest, with several values, are in `entries.tsv`.")
    A("")
    A("```")
    for e in cd:
        A("%s %06X %-10s %-6s D %s DB %s x%d" % (fa(e[0]), e[1], e[2], e[5], e[6], e[7], e[8]))
    A("```")
    A("")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")
