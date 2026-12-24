#!/usr/bin/env python3
"""Find code that static tracing from the vectors does not reach, and record it as
heuristic seeds.

    python tools/dis/discover.py            rewrite db/modules/*/seeds.auto.txt
    python tools/dis/discover.py --check    report only

It rewrites a file in every module: run it on a tree nobody else is changing and commit the
result on its own. It starts from the trace of the tier 1 seeds plus every hand-written seed
(db/seeds.txt, db/modules/*/trace.txt) and adds:

  tier 2  code that directly follows traced code -- after a return/jump, after a jump
          table, or after $00/$FF filler behind those -- when a strict speculative decode
          succeeds and really tracing it causes no damage;
  tier 3  code inside data gaps: targets of 16-bit immediates and PEA operands of traced
          code, and bytes after a return/jump byte pattern in a gap flanked by code, when
          the decode also looks statistically like this game's code.

"Damage" is a BRK/COP/STP/WDM opcode, an instruction overlapping another, an operand-width
conflict, a jump or call into the I/O area, the same byte executing in two banks, or code
running into a range marked `notcode`. A candidate that causes damage is rolled back and
banned. Neither tier is proof: the result is a list of seeds marked t2/t3 that runtime
evidence must confirm or reject.

"""
import math
import os
import time
from collections import Counter

from snesdis import cli
from snesdis import c816
from snesdis.c816 import to_off, canon, fa, TERMINATORS
from snesdis.mapping import M
from snesdis import db as dbmod
from snesdis.trace import run as tracemod

AUTO = "seeds.auto.txt"
LONG_LOADS = frozenset(range(0x0F, 0x100, 0x10)) - {0x8F, 0x9F}         # ora, and, eor, adc, lda, cmp, sbc with a long address
DAMAGE_KEYS = ("overlap", "flag_conflict", "forbidden", "io_call", "bank_conflict")


def damage(t):
    return len(t.badlog) + sum(len(t.diag[k]) for k in DAMAGE_KEYS)


def instr_at_end(t, img, a):
    """Offset of the traced instruction whose last byte is at a-1, else None."""
    for back in range(1, 5):
        s = a - back
        if s < 0:
            break
        if t.kind[s] == 1:
            fl = sorted(t.iflags[s])[0]
            return s if s + c816.oplen(img[s], fl[0], fl[1]) == a else None
        if t.kind[s] == 0:
            return None
    return None


_DB = None


def known_data(t, img):
    """Bytes that are no code: the jump tables found and declared (`codetable`), and what traced code loads by a long address,
    `lda $C61234,x`. Data stands right behind the routine that reads it, and short records decode as well as code does."""
    out = t.table_data_bytes()
    for (s, e, *_rest) in getattr(t, "codetables", ()):
        out.update(range(to_off(s), to_off(s) + (e - s)))
    for o in t.iflags:
        if o < M.size and t.kind[o] == 1 and img[o] in LONG_LOADS:
            to = to_off(int.from_bytes(img[o + 1:o + 4], "little"))
            if to is not None and to < M.size:
                out.update((to, to + 1) if any(f[0] == 0 for f in t.iflags[o]) else (to,))
    return out


def region_bank(off):
    """Run bank the module map gives for a ROM offset."""
    r = _DB.region_at(canon(off))
    return r.run if r is not None else M.bank_of(off)


def bank_choices(start, hint):
    """Run banks to try for code at ROM offset `start`: the neighbour's bank first, then the
    other views of the same bytes (the canonical bank, then [run] mirrors of the profile)."""
    out = [hint] + [b for b in M.run_banks(start) if b != hint]
    return [b for b in out if M.bank_of_run(start, b) is not None]


DEBUG = set()                # ROM offsets whose candidate decisions are printed (--debug C259F7,...)
WRONG_BANK = (906, 908)      # tracer.plausible failure codes: jump / call into the I/O area


def try_candidate(t, start, banks, order, banned, accepted, tier, extra_ok=None):
    """Try to accept code at ROM offset `start`. The first bank is the one the module map
    gives; the other view of the bytes is tried only when the first attempt fails because
    a JSR/JMP lands in the I/O area (the signature of the wrong bank).
    Returns 'accepted', 'rolled' or 'no'."""
    wrong_bank = False
    for bi, bank in enumerate(banks):
        if bi > 0 and not wrong_bank:
            break
        pc = M.bank_of_run(start, bank)
        for (m, x) in order:
            if (start, bank, m, x) in banned:
                continue
            t.strict = True
            good = t.plausible(pc, m, x, budget=1500)
            t.strict = False
            if start in DEBUG:
                print("  debug %s tier %d m%d x%d: plausible=%s count=%d fail=%s extra=%s" % (
                    fa(pc), tier, 8 if m else 16, 8 if x else 16, good, t.pl_count,
                    None if good or not t.pl_fail else "%s/%d" % (fa(t.pl_fail[0]), t.pl_fail[1]),
                    None if not good or extra_ok is None else extra_ok(t)))
            if not good and t.pl_fail is not None and t.pl_fail[1] in WRONG_BANK:
                wrong_bank = True
            if not good or t.pl_count == 0:
                continue
            if extra_ok is not None and not extra_ok(t):
                continue
            d0 = damage(t)
            k0 = t.kind.count(0)
            t.seed(pc, m, x, as_func=True)
            t.run()
            if damage(t) != d0:
                banned.add((start, bank, m, x))
                return "rolled"
            accepted.append((pc, m, x, tier, k0 - t.kind.count(0)))
            return "accepted"
    return "no"


def probable_pass(t, img, banned, verbose, max_iter=80):
    hist = Counter(img[o] for o in range(M.size) if t.kind[o] == 1)
    t.rare_ops = set(op for op in range(256) if hist[op] == 0)
    t.code_banks = set(M.bank_of(o) for o in range(M.size) if t.kind[o] == 1)
    t.cur_tier = 2
    t.need_closed = False
    t.prov = {}
    accepted = []
    for it in range(max_iter):
        snap = t.snapshot()
        acc0 = len(accepted)
        t.tabledata = known_data(t, img)
        tab_end = {}
        for site, (tab, ents, _) in t.tables.items():
            to = to_off(tab)
            if to is not None and ents:
                tab_end[to + 2 * len(ents)] = site
        new = 0
        rolled = False
        o = 1
        while o < M.size and not rolled:
            if t.kind[o] == 0 and o not in t.tabledata and (t.kind[o - 1] != 0 or (o - 1) in t.tabledata):
                pred = instr_at_end(t, img, o)
                src = None
                if (o - 1) in t.tabledata:
                    src = tab_end.get(o)
                elif pred is not None and img[pred] in TERMINATORS:
                    src = pred
                if src is not None:
                    pf = sorted(t.iflags[src])
                    hint = region_bank(o)
                    a = o
                    while a < M.size and t.kind[a] == 0 and img[a] in (0xFF, 0x00) and a - o < 64:
                        a += 1
                    order = list(pf) + [f for f in ((1, 0), (0, 0), (1, 1), (0, 1)) if f not in pf]
                    # behind a jump table (or filler) the next bytes are as likely data as code:
                    # ask for more than a couple of instructions that happen to decode
                    after_table = (o - 1) in t.tabledata
                    for start in ((o, a) if a != o else (o,)):
                        if start >= M.size or t.kind[start] != 0 or start in t.forbid:
                            continue
                        need = (lambda tr: tr.pl_known_calls >= 1 or tr.pl_count >= 6) if (after_table or start != o) else None
                        r = try_candidate(t, start, bank_choices(start, hint), order, banned, accepted, 2, need)
                        if r == "rolled":
                            rolled = True
                            break
                        if r == "accepted":
                            new += 1
                            t.tabledata = known_data(t, img)
                            break
            o += 1
        if rolled:
            t.restore(snap)
            del accepted[acc0:]
            if verbose:
                print("tier 2 pass %d: rolled back (%d banned)" % (it, len(banned)))
            continue
        # code pointers stored to declared slots by the code accepted so far (stronger evidence
        # than anything tier 3 has, so they go in before it)
        n0 = len(accepted)
        tracemod.apply_immslots(t, img, _DB, log=accepted)
        new += len(accepted) - n0
        t.cur_tier = 2
        if verbose:
            print("tier 2 pass %d: accepted %d, code bytes %d" % (it, new, sum(1 for k in t.kind[:M.size] if k)))
        if not new:
            break
    return accepted


def interior_pass(t, img, banned, verbose, kinds="ab", max_iter=40, min_llr=0.6):
    hist = Counter(img[o] for o in range(M.size) if t.kind[o] == 1)
    tot = sum(hist.values())
    t.llr = [math.log(((hist[op] + 0.5) / (tot + 128)) / (1 / 256.0)) for op in range(256)]
    t.rare_ops = set(op for op in range(256) if hist[op] == 0)
    t.cur_tier = 3
    t.need_closed = True
    accepted = []

    def looks_like_code(tr):
        return tr.pl_llr / tr.pl_count >= min_llr and (tr.pl_known_calls >= 1 or tr.pl_count >= 8)

    for it in range(max_iter):
        snap = t.snapshot()
        acc0 = len(accepted)
        t.tabledata = known_data(t, img)
        cands = []
        # (a) 16-bit immediates and PEA operands of traced code that point at an untraced byte of the same bank
        for o in (range(M.size) if "a" in kinds else ()):
            if t.kind[o] != 1:
                continue
            op = img[o]
            fl = t.iflags[o]
            tgt = None
            if op == 0xA9 and any(f[0] == 0 for f in fl):
                tgt = img[o + 1] | (img[o + 2] << 8)
            elif op in (0xA2, 0xA0) and any(f[1] == 0 for f in fl):
                tgt = img[o + 1] | (img[o + 2] << 8)
            elif op == 0xF4:
                tgt = img[o + 1] | (img[o + 2] << 8)
            if tgt is None:
                continue
            bank = t.ibank.get(o, M.bank_of(o))
            for tt in ((tgt, tgt + 1) if op == 0xF4 else (tgt,)):
                to = to_off((bank << 16) | (tt & 0xFFFF))
                if to is not None and to < M.size and t.kind[to] == 0 and to not in t.tabledata and to not in t.forbid:
                    cands.append((to, region_bank(to), sorted(fl)))
        # (b) bytes after a return/jump byte pattern inside a gap flanked by traced code
        o = 0 if "b" in kinds else M.size
        while o < M.size:
            if t.kind[o] == 0:
                s0 = o
                s0bank = M.bank_of(o)
                while o < M.size and t.kind[o] == 0 and M.bank_of(o) == s0bank:
                    o += 1
                e0 = o
                if e0 - s0 >= 8 and s0 > 0 and t.kind[s0 - 1] != 0 and e0 < M.size and t.kind[e0] != 0:
                    q = s0 - 1
                    while q > 0 and t.kind[q] != 1:
                        q -= 1
                    pf = sorted(t.iflags.get(q, [(1, 0)]))
                    bank = region_bank(s0)
                    for a in range(s0, e0 - 1):
                        b = img[a]
                        nxt = None
                        if b in (0x60, 0x6B, 0x40):
                            nxt = a + 1
                        elif b == 0x4C:
                            nxt = a + 3
                        elif b == 0x80:
                            nxt = a + 2
                        elif b == 0x5C:
                            nxt = a + 4
                        if nxt is not None and nxt < e0 and nxt not in t.forbid:
                            # the "jump" may be data: if its operand bytes also start a clean
                            # decode, the alignment is unknown -- leave it for better evidence
                            ambiguous = False
                            for alt in range(a + 1, nxt):
                                t.strict = True
                                okalt = t.plausible(M.bank_of_run(alt, bank), pf[0][0], pf[0][1], budget=200)
                                t.strict = False
                                if okalt and t.pl_count >= 6:
                                    ambiguous = True
                                    break
                            if not ambiguous:
                                cands.append((nxt, bank, pf))
            else:
                o += 1
        new = 0
        rolled = False
        for (to, hint, pf) in cands:
            if t.kind[to] != 0:
                continue
            order = list(pf) + [f for f in ((0, 0), (1, 0)) if f not in pf]
            r = try_candidate(t, to, bank_choices(to, hint), order, banned, accepted, 3, looks_like_code)
            if r == "rolled":
                rolled = True
                break
            if r == "accepted":
                new += 1
        if rolled:
            t.restore(snap)
            del accepted[acc0:]
            if verbose:
                print("tier 3 pass %d: rolled back (%d banned)" % (it, len(banned)))
            continue
        if verbose:
            print("tier 3 pass %d: accepted %d, code bytes %d" % (it, new, sum(1 for k in t.kind[:M.size] if k)))
        if not new:
            break
    return accepted


HEADER = ("# Heuristic trace seeds written by tools/dis/discover.py -- do not edit by hand.\n"
          "# t2 = code that directly follows traced code and decodes cleanly;\n"
          "# t3 = code inside a data gap, accepted on decode statistics.\n"
          "# n= is the order the seeds were accepted in; the tracer applies them in that order.\n"
          "# Neither is proven. To reject one, add `notcode <range>` to trace.txt in this directory;\n"
          "# to confirm one, add it to trace.txt as a t1 seed (see docs/database.md, \"Tracing\").\n")


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("--check", action="store_true", help="report only, write nothing")
    ap.add_argument("-q", action="store_true", help="do not list the seeds while they are found")
    ap.add_argument("--debug", metavar="ADDR[,ADDR...]", help="say why these candidates are taken or left")
    args = ap.parse_args(argv)
    for a in args.debug.split(",") if args.debug else ():
        DEBUG.add(to_off(c816.parse_addr(a)))
    check = args.check
    verbose = not args.q
    t0 = time.time()
    global _DB
    database = _DB = dbmod.DB(load_code=False)
    database.seeds = [s for s in database.seeds if os.path.basename(s[6]) != AUTO]
    img = tracemod.load_image(database)
    t, bad = tracemod.run_trace(img, database, False, immslots=False)
    base = sum(1 for k in t.kind[:M.size] if k)
    # banks that long operands of tier 1 code name: a candidate using any other bank is not code
    for o in range(M.size):
        if t.kind[o] == 1 and t.tier[o] == 1 and c816.OPLEN[img[o]][0] == 4:
            t.long_banks.add(img[o + 3])
    print("base trace (tier 1 and hand-written seeds): %d code bytes, damage %d" % (base, damage(t)))
    banned = set()
    order_log = []                  # seeds in the order they were applied: the retrace repeats it
    acc2 = probable_pass(t, img, banned, verbose)
    order_log += acc2
    c2 = sum(1 for k in t.kind[:M.size] if k)
    acc3 = []

    def settle(kinds):
        """Alternate tier 3 candidates of the given kinds with tier 2 until nothing is added."""
        for _ in range(8):
            a3 = interior_pass(t, img, banned, verbose, kinds)
            order_log.extend(a3)
            acc3.extend(a3)
            a2 = probable_pass(t, img, banned, verbose)
            order_log.extend(a2)
            acc2.extend(a2)
            if not (a2 or a3):
                break

    # addresses named by immediates first (a reference exists), byte patterns in gaps last
    settle("a")
    c3 = sum(1 for k in t.kind[:M.size] if k)
    settle("b")
    settle("ab")
    c4 = sum(1 for k in t.kind[:M.size] if k)
    print("tier 2: %d seeds; tier 3: %d seeds; code bytes %d -> %d -> %d -> %d; %d candidates banned; %.0fs" % (
        len(acc2), len(acc3), base, c2, c3, c4, len(banned), time.time() - t0))
    per = {}
    for seq, (pc, m, x, tier, gained) in enumerate(order_log, 1):
        mod = database.module_at(canon(to_off(pc)))
        per.setdefault(mod, []).append((pc, m, x, tier, seq))
    for mod in database.module_names():
        lst = sorted(per.get(mod, []))
        path = os.path.join(database.dir, "modules", mod, AUTO)
        text = HEADER + "".join("seed %s m%d x%d t%d n=%d\n" % (fa(pc), 8 if m else 16, 8 if x else 16, tier, seq)
                                for (pc, m, x, tier, seq) in lst)
        if not lst:
            if os.path.exists(path) and not check:
                os.remove(path)
                try:
                    os.rmdir(os.path.dirname(path))      # only succeeds for an empty, stale directory
                except OSError:
                    pass
            continue
        if not check:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        print("  %-12s %4d seeds" % (mod, len(lst)))
    if not check:
        print("now run: python tools/dis/trace.py")
    return 0
