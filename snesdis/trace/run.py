#!/usr/bin/env python3
"""Trace the ROM from the seeds in the database and write the code map.

    python tools/dis/trace.py                 retrace, rewrite db/modules/*/code.txt
    python tools/dis/trace.py --check         retrace, report differences, write nothing
    python tools/dis/trace.py --module NAME   rewrite only that module's code.txt
    python tools/dis/trace.py --out DIR       write the code maps under DIR/<module>/code.txt
    python tools/dis/trace.py --set-run       also write run=BB in db/modules.txt for every file whose code
                                              all runs in one bank that is not the one the file says
                                              (a whole-bank file is cut at $8000 when that bank shows
                                              only the upper half)
    python tools/dis/trace.py --accept-drop   write a map with much less code than the recorded one

Inputs : db/seeds.txt, db/modules/*/trace.txt, db/modules.txt (see docs/database.md)
Outputs: db/modules/<module>/code.txt   (code ranges with entry M/X state and tier,
                                         jump tables found at dispatch sites)

The trace is a pure function of the ROM and the seed files: tier 1 seeds (vectors and
hand-verified entries) are traced to a fixed point first, then tier 2 and tier 3 seeds
(heuristic: code that was accepted because it decodes cleanly, not because a path from a
vector reaches it) in address order.

A heuristic seed that starts in a `notcode` range, or inside the operand of an instruction
traced from another seed, is not traced; it is listed, and the next discover.py run leaves
it out. Exit status 1 means the trace did damage (a bad opcode, an overlap, a width
conflict, a call into I/O, code in two banks, code running into `notcode`) or, with
--check, that the code map would change.

The last lines say how much of the ROM looks like code and is not traced, and how many jumps go to places the
database does not know; dispatch.py lists them.
"""
import collections
import os
import time

from snesdis import cli
from snesdis import c816
from snesdis import profile as gameprofile
from snesdis.c816 import OPS, oplen, to_off, canon, fa
from snesdis.mapping import M
from snesdis.trace.tracer import BANK_JUMPS, Tracer, other_view
from snesdis.build import overlays
from snesdis import db as dbmod

ROUNDS = 4
DAMAGE_KEYS = ("overlap", "flag_conflict", "forbidden", "io_call", "bank_conflict")


def load_image(database, rom_path=None):
    """ROM bytes followed by the unpacked overlays; registers the overlays in c816."""
    rom = gameprofile.current().read_rom(rom_path)
    img = bytearray(rom)
    img += overlays.load(rom, database)
    img += bytes(16)
    return bytes(img)


def map_lines(text):
    """The lines of a code map that say something: no comments, no blank lines. None for no file."""
    if text is None:
        return None
    return [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]


def image_size():
    n = M.size
    for (s, e, vo) in c816.OVERLAYS:
        n = max(n, vo + e - s)
    return n


def new_tracer(img, database, prev_summary, bases):
    t = Tracer(img)
    t.preserve |= database.preserve
    t.returns.update(database.returns)
    t.blacklist |= database.skipcall
    t.nobranch |= database.nobranch
    t.noexit |= database.noexit
    t.mxforce.update(database.mxforce)
    t.inline.update({to_off(a): v[:2] for a, v in database.inlinetables.items() if to_off(a) is not None})
    t.services.update(database.services)
    for site, n in database.tablelen.items():
        o = to_off(site)
        if o is not None:
            t.table_limit[o] = n
    for (s, e) in database.anybank:
        o = to_off(s)
        if o is not None:
            t.anybank.update(range(o, o + (e - s)))
    for (s, e) in database.notcode:
        o = to_off(s)
        if o is not None:
            for i in range(o, o + (e - s)):
                t.forbid.add(i)
    t.prev_summary = prev_summary
    t.table_bases = bases
    return t


def run_trace(img, database, verbose=False, immslots=True):
    # tier 1 seeds first (to a fixed point), then hand-written heuristic seeds by tier and
    # address, then the discovered ones in the order discover.py accepted them (n=)
    tier1 = [s for s in database.seeds if s[3] <= 1]
    later = sorted((s for s in database.seeds if s[3] > 1),
                   key=lambda s: (1, s[8], 0) if s[8] else (0, s[3], s[0]))
    tables = [(s, e, bank, m, x, less, sites, [
        None if w & 0xFFFF in (0, 0xFFFF) else (w & 0xFF0000 if size == 3 else bank << 16) | (w + less) & 0xFFFF for w in (
            int.from_bytes(img[o:o + size], "little") for o in range(to_off(s), to_off(s) + (e - s), size))], size, func)
        for (s, e, bank, m, x, less, sites, _f, _l, size, func) in database.codetables if to_off(s) is not None]
    prev_summary = None
    bases = set()
    go_on = set()
    t = None
    for r in range(ROUNDS + 1):
        if r == ROUNDS:
            # one round more for declared tables that ended at an entry which does not decode: go on behind it.
            # Not before: while the widths some routine returns with are unknown, good entries look like that too
            go_on = set(o for o, n in t.table_limit.items() if o in t.tables and len(t.tables[o][1]) < n)
            if not go_on:
                break
        t = new_tracer(img, database, prev_summary, bases)
        t.go_on = go_on
        for (a, m, x, tier, func, *_rest) in tier1:
            t.seed(a, m, x, as_func=func)
        for (s, e, _bank, m, x, _less, _sites, targets, _size, func) in tables:
            t.table_bases.add(to_off(s))
            t.tabledata.update(range(to_off(s), to_off(s) + (e - s)))
            for a in targets:
                if a is not None:
                    t.seed(a, m, x, as_func=func)
        t.run()
        t.codetables = tables
        while t.settle_returns(jump_targets(t, database)):
            t.run()
        prev_summary = {k: set(v) for k, v in t.summary.items() if v}
        bases = set(to_off(v[0]) for v in t.tables.values() if to_off(v[0]) is not None)
        if verbose:
            print("round %d: code bytes %d, tables %d" % (r, sum(1 for k in t.kind[:M.size] if k), len(t.tables)))
    if immslots:
        # all that the confirmed code leads to, by kept addresses too, before a heuristic seed: what both reach is confirmed
        follow_kept(t, img, database)
        t.immslot_rejected.clear()
    bad_seeds = []          # (address, file, line, reason); reason "damage" is an error
    for (a, m, x, tier, func, mod, path, line, _seq) in later:
        off = to_off(a)
        if off is not None and off in t.forbid:
            # the seed starts in a `notcode` range: it has been rejected (the way the header
            # of seeds.auto.txt describes), so it is not traced
            bad_seeds.append((a, path, line, "notcode"))
            continue
        if off is not None and (t.kind[off] == 2 or (t.kind[off] == 0 and any(
                t.kind[off + q] for q in range(1, oplen(img[off], m, x))))):
            # the seed points into the operand of an instruction traced from a better seed: drop it
            # (a discovered seed that runtime evidence has since disproved)
            bad_seeds.append((a, path, line, "operand"))
            continue
        d0 = len(t.badlog) + sum(len(t.diag[k]) for k in DAMAGE_KEYS)
        t.cur_tier = tier
        t.seed(a, m, x, as_func=func)
        t.run()
        d1 = len(t.badlog) + sum(len(t.diag[k]) for k in DAMAGE_KEYS)
        if d1 != d0:
            bad_seeds.append((a, path, line, "damage"))
    if immslots:
        follow_kept(t, img, database)
    return t, bad_seeds


def follow_kept(t, img, database):
    """The addresses that the program stores for a later jump, and the returns that they settle, until nothing new turns up."""
    t.immptrs = apply_immslots(t, img, database)
    while t.settle_returns(jump_targets(t, database)):
        t.run()
        t.immptrs = apply_immslots(t, img, database)


def jump_targets(t, database):
    """{offset of a jump: [the addresses that an `ijump` or a `codetable ... site=` line gives it]}"""
    out = {}
    for (a, slot, targets, _f, _l) in database.ijumps:
        out.setdefault(to_off(a), []).extend(targets + [p[1] for p in getattr(t, "immptrs", ()) if slot is not None and p[2] == slot])
    for (_s, _e, _bank, _m, _x, _less, sites, targets, *_more) in t.codetables:
        for a in sites:
            out.setdefault(to_off(a), []).extend(b for b in targets if b is not None)
    return out


STORE_OPS = {0x8D: "a", 0x9D: "a", 0x99: "a", 0x8E: "a", 0x8C: "a", 0x85: "d", 0x95: "d", 0x86: "d", 0x84: "d",
             0x96: "d", 0x94: "d", 0x8F: "l", 0x9F: "l"}
WAYS = 8                        # of the ways that meet in one place, as many are kept beside the one that falls into it
LOAD_IMM = {0xA9: 0, 0xA2: 1, 0xA0: 1}         # opcode -> which flag gives the width (0 = m, 1 = x)


def immslot_scan(t, img, database):
    """Immediates that are stored to a declared code-pointer slot (`immslot` lines).
    -> [(site offset, target address, m, x, None, db.Kept or None)]"""
    out = []
    if not database.immslots:
        return out
    for (s, e, slot, m, x, less) in database.immslots:
        o = to_off(s)
        end = o + (e - s)
        while o < end:
            if t.kind[o] != 1 or img[o] not in LOAD_IMM:
                o += 1
                continue
            fl = t.iflags[o]
            if any(f[LOAD_IMM[img[o]]] for f in fl):          # 8-bit in some state: not a pointer
                o += 1
                continue
            val = img[o + 1] | (img[o + 2] << 8)
            j = o + 3
            hit = False
            while t.kind[j] == 1 and img[j] in STORE_OPS:
                ln = c816.OPLEN[img[j]][0]
                operand = int.from_bytes(img[j + 1:j + ln], "little")
                if operand == slot and (STORE_OPS[img[j]] in ("a", "l") or slot < 0x100):
                    hit = True
                j += ln
            if hit:
                bank = t.ibank.get(o, M.bank_of(o))
                out.append((o, (bank << 16) | (val + less) & 0xFFFF, m, x, None, database.immslot_cpu.get((s, e, slot))))
            o += 3
    return out


REG_WRITERS = {"A": ("LDA", "PLA", "TXA", "TYA", "TDC", "TSC", "XBA", "ADC", "SBC", "AND", "ORA", "EOR"),
               "X": ("LDX", "PLX", "TAX", "TSX", "TYX", "INX", "DEX"),
               "Y": ("LDY", "PLY", "TAY", "TXY", "INY", "DEY")}
REG_LOAD = {"A": 0xA9, "X": 0xA2, "Y": 0xA0}


def immarg_scan(t, img, database):
    """16-bit immediates loaded into a register that still holds them at a call of a routine declared with
    `immarg`, or at a jump to it (the routine stores the register into a code-pointer slot).
    -> [(site offset, target address, m, x, slot, db.ImmArg)]"""
    out = []
    if not getattr(database, "immargs", None):
        return out
    want = {}
    named = {to_off(p[0]) for p in database.ptrimms}
    t.told_jumps = set()
    for ia in database.immargs:
        o = to_off(ia.routine)
        if o is not None:
            want[o] = ia
    for o in sorted(k for k in t.iflags if k < M.size):
        op = img[o]
        if op not in (0x20, 0x22, 0x4C, 0x5C, 0x80, 0x82) or t.kind[o] != 1:
            continue
        if op in (0x20, 0x4C):
            bank = t.ibank.get(o, M.bank_of(o))
            tg = to_off((bank << 16) | img[o + 1] | (img[o + 2] << 8))
        elif op in (0x80, 0x82):
            n = op == 0x82
            tg = o + 2 + n + int.from_bytes(img[o + 1:o + 2 + n], "little", signed=True)
        else:
            tg = to_off(img[o + 1] | (img[o + 2] << 8) | (img[o + 3] << 16))
        if tg not in want:
            continue
        ia = want[tg]
        reg, breg = ia.reg, ia.bank
        found = {}                     # register -> (immediate, site, wide)
        # walk back over straight-line code that leaves the register alone
        j = o
        for _ in range(12):
            k = None
            for back in range(1, 5):
                if j - back >= 0 and t.kind[j - back] == 1:
                    k = j - back
                    break
                if j - back < 0 or t.kind[j - back] == 0:
                    break
            if k is None:
                break
            fl = t.iflags[k]
            st = min(fl)
            if k + c816.oplen(img[k], st[0], st[1]) != j:
                break
            mn = c816.OPS[img[k]][0]
            for r in (reg, breg):
                if r is not None and r not in found and img[k] == REG_LOAD[r]:
                    wide = all(not f[0 if r == "A" else 1] for f in fl)
                    found[r] = (img[k + 1] | (img[k + 2] << 8 if wide else 0), k, wide)
            if reg in found and (breg is None or breg in found):
                val, site, wide = found[reg]
                if wide:
                    bank = t.ibank.get(site, M.bank_of(site)) if breg is None else found[breg][0] & 0xFF
                    if op not in (0x20, 0x22) and site in named and not ia.regs:
                        t.told_jumps.add(site)
                    out.append((site, (bank << 16) | val + ia.minus1 & 0xFFFF, ia.m, ia.x, ia.slot, ia))
                break
            if any(mn in REG_WRITERS[r] for r in (reg, breg) if r is not None and r not in found) or img[k] in c816.TERMINATORS or mn in ("JSR", "JSL", "MVN", "MVP") or \
                    img[k] in (0x10, 0x30, 0x50, 0x70, 0x90, 0xB0, 0xD0, 0xF0):
                break
            j = k
    return out


def hook_scan(t, img, hooks):
    """24-bit code addresses that are stored to a declared cell (`hook` lines): the low word and the bank
    byte come from immediates in one stretch of straight-line code. A low word that is stored alone
    keeps the bank of the code that stores it. A branch ahead takes its immediates along: where two ways meet, the store has one address of each.
    -> [(site offset of the low word, target address, m, x, cell)]"""
    out = []
    if not hooks:
        return out
    want, minus1 = {}, {}
    for (cell, m, x, less, far) in hooks:
        c = cell & 0xFFFF if (cell >> 16) & 0x7F < 0x40 or cell < 0x7E2000 else cell
        minus1[cell] = less
        want[c] = (cell, 0, m, x)
        if far:
            want.setdefault(c + 2, (cell, 2, m, x))
            want.setdefault(c + 1, (cell, 1, m, x))    # a 16-bit store of the middle and the bank byte

    def flush(cells):
        for cell, c in cells.items():
            if c.get(0):
                for v in c[0][0], *c["ways"]:
                    out.append((v[2], t.ibank.get(v[2], M.bank_of(v[2])) << 16 | (v[0] + minus1[cell]) & 0xFFFF, *c[0][1:], cell))

    regs, cells, nxt = {}, {}, None        # register -> (immediate, bytes, site); cell -> {0: , 2: , "ways": other low words}
    others, ahead = [], collections.defaultdict(list)        # registers as other ways have them here; address -> those of the branches to it
    for o in sorted(k for k in t.iflags if k < M.size):
        op = img[o]
        m, x = min(t.iflags[o])
        ln = oplen(op, m, x)
        if o != nxt:
            flush(cells)
            regs, cells, others = {}, {}, []
        if o in ahead:
            others = list({tuple(sorted(r.items())): r for r in others + ahead.pop(o)}.values())[:WAYS]
            if o != nxt and others:
                regs = others.pop(0)
        nxt = o + ln if op not in c816.TERMINATORS else None
        operand = int.from_bytes(img[o + 1:o + ln], "little")
        mn = OPS[op][0]
        if mn in ("BRA", "BRL") or op in c816.COND_BRANCH:
            to = o + ln + int.from_bytes(img[o + 1:o + ln], "little", signed=True)
            if to >= o + ln:
                ahead[to] += [dict(r) for r in (regs, *others) if r]
        if op in LOAD_IMM:
            for r in regs, *others:
                r[mn[2]] = (operand, ln - 1, o)
        elif op in STORE_OPS:
            hit = want.get(operand)
            if hit is not None and OPS[op][1] in ("a", "al", "d"):
                cell, part, tm, tx = hit
                v = regs.get(mn[2])
                wide = not (m if mn == "STA" else x)
                c = cells.setdefault(cell, {})
                if part == 0 and c.get(0):             # the cell gets another address: the first one stands alone
                    flush({cell: c})
                if part == 1:
                    if not (wide and v is not None and v[1] == 2):
                        continue
                    part, v = 2, (v[0] >> 8, 1, v[2])
                if v is None or (part == 0 and not (wide and v[1] == 2)):
                    c[part] = None                     # not an immediate: nothing is known of the cell
                else:
                    c[part] = (v, tm, tx)
                if part == 0:
                    ways = [r[mn[2]] for r in others if wide and mn[2] in r and r[mn[2]][1] == 2 and r[mn[2]] != v]
                    if ways and c[0] is None:
                        c[0] = (ways.pop(0), tm, tx)
                    c["ways"] = ways
                if 0 in c and 2 in c:
                    if c[0] and c[2]:
                        for w in dict.fromkeys((c[0][0], *c["ways"])):
                            out.append((w[2], (c[2][0][0] & 0xFF) << 16 | (w[0] + minus1[cell]) & 0xFFFF, tm, tx, cell))
                    cells.pop(cell)
        else:
            for r, names in REG_WRITERS.items():
                if mn in names:
                    for one in regs, *others:
                        one.pop(r, None)
            if mn in ("JSR", "JSL", "MVN", "MVP", "PLB"):
                regs, others = {}, []
    flush(cells)
    return out


VECTOR_REGS = {0x2203: "reset", 0x2205: "nmi", 0x2207: "irq", 0x220C: "nmi", 0x220E: "irq"}


def vector_scan(t, img):
    """SA-1 cartridges: constants that are stored to a register which holds a start address, $2203-$2208 of the SA-1, $220C-$220F of the
    main processor. They are addresses in bank $00. A handler gets 16-bit registers, as those of the vectors in the ROM do (kit/new.py).
    In RAM such a handler is a JML that the program builds: its address is a cell like that of a `hook` line; what the SA-1 calls
    $0000-$07FF is $3000-$37FF of the main processor, which writes it.
    -> [(site offset, target address, m, x, processor)], [hooks], {cell of a hook: processor}"""
    out, hooks, cpu = [], [], {}
    if M.mode != "sa1":
        return out, hooks, cpu
    regs, nxt = {}, None                    # register -> (immediate, bytes, site)
    for o in sorted(k for k in t.iflags if k < M.size):
        op = img[o]
        ln = oplen(op, *min(t.iflags[o]))
        if o != nxt:
            regs = {}
        nxt = o + ln if op not in c816.TERMINATORS else None
        operand = int.from_bytes(img[o + 1:o + ln], "little")
        mn, mode = OPS[op]
        if op in LOAD_IMM:
            regs[mn[2]] = (operand, ln - 1, o)
        elif mn in ("STA", "STX", "STY"):
            v, index = regs.get(mn[2]), {"dx": "X", "ax": "X", "dy": "Y", "ay": "Y"}.get(mode)
            at = operand if mode in ("a", "al") else operand + regs[index][0] if index in regs and regs[index][1] == 2 else None
            what = VECTOR_REGS.get(at & 0xFFFF) if at is not None and not at & 0x400000 else None
            if what is None or v is None or v[1] != 2:
                continue
            w = 1 if what == "reset" else 0
            who = "sa1" if at & 0xFFFF < 0x2209 else "main"
            if v[0] >= 0x8000:
                out.append((v[2], v[0], w, w, who))
            elif v[0] < 0x2000:
                cell = v[0] + 1 + (0x3000 if who == "sa1" and v[0] < 0x800 else 0)
                hooks.append((cell, w, w, 0, True))
                cpu[cell] = who
        else:
            for r, names in REG_WRITERS.items():
                if mn in names:
                    regs.pop(r, None)
            if mn in ("JSR", "JSL", "MVN", "MVP"):
                regs = {}
    return out, hooks, cpu


def apply_immslots(t, img, database, log=None):
    """Seed the code addresses found by immslot_scan (tier of the storing instruction) until
    nothing new turns up. Returns the final list for the code map. `log` collects the seeds
    that were applied, as (address, m, x, tier, 0)."""
    kept = {"sa1": dbmod.Kept("sa1"), "main": dbmod.Kept("main")}
    while True:
        started, cells, cpu = vector_scan(t, img)
        cpu.update(database.cell_cpu)
        cells = [h for h in dict.fromkeys(cells) if h[0] not in [c[0] for c in database.hooks]]
        found = immslot_scan(t, img, database) + immarg_scan(t, img, database) + \
            [f[:4] + (None, kept.get(cpu.get(f[4]))) for f in hook_scan(t, img, database.hooks + cells)] + \
            [f[:4] + (None, kept[f[4]]) for f in started]
        new = False
        for (site, target, m, x, _slot, how) in found:
            to = to_off(target)
            if to is None or to >= M.size or t.kind[to] == 2 or to in t.forbid:
                continue
            if t.kind[to] == 1 and (m, x) in t.iflags[to]:
                continue
            if (site, target) in t.immslot_rejected:
                continue
            t.strict = True
            good = t.plausible(target, m, x, budget=1500)
            t.strict = False
            if not good:
                # the value does not decode as code that fits the code around it: not a handler
                t.immslot_rejected.add((site, target))
                continue
            save = t.cur_tier
            t.cur_tier = max(t.tier[site], 1)
            t.seed(target, m, x, as_func=how is None or how.func)
            t.run()
            if log is not None:
                log.append((target, m, x, t.cur_tier, 0))
            t.cur_tier = save
            new = True
        if not new:
            return [(s, tg, slot, how) for (s, tg, m, x, slot, how) in dict.fromkeys(found)
                    if to_off(tg) is not None and t.kind[to_off(tg)] == 1 and (m, x) in t.iflags[to_off(tg)]]


def code_ranges(t, img, database):
    """Linear ranges of instructions with a single entry M/X state: a new range starts where
    the traced state is not what REP/SEP tracking from the previous instruction gives, where
    the tier changes, at a gap, and at a source-file boundary."""
    out = []
    cur = None                      # [start, end, m, x, tier, (m, x) now]
    n = image_size()
    kind = t.kind
    iflags = t.iflags
    o = 0
    starts = sorted(k for k in iflags if k < n)
    for o in starts:
        fl = iflags[o]
        tier = t.tier[o]
        reg = database.region_at(canon(o))
        if cur is not None and cur[1] == o and cur[5] in fl and cur[4] == tier and cur[6] is reg:
            st = cur[5]
        else:
            if cur is not None:
                out.append(cur)
            st = min(fl) if (cur is None or cur[1] != o or cur[5] not in fl) else cur[5]
            # prefer a state consistent with the previous instruction when there is a choice
            cur = [o, o, st[0], st[1], tier, st, reg]
        op = img[o]
        m, x = st
        ln = oplen(op, m, x)
        if op == 0xC2:
            v = img[o + 1]
            if v & 0x20: m = 0
            if v & 0x10: x = 0
        elif op == 0xE2:
            v = img[o + 1]
            if v & 0x20: m = 1
            if v & 0x10: x = 1
        cur[1] = o + ln
        cur[5] = (m, x)
    if cur is not None:
        out.append(cur)
    return out


def render(t, img, database):
    """-> {module: text of code.txt}, plus a list of warnings."""
    warns = []
    per = {}
    head = ("# Code map written by tools/dis/trace.py -- do not edit by hand.\n"
            "# Change the seeds (db/seeds.txt, trace.txt in this directory) and re-run the tracer.\n"
            "# code <range> <A width> <index width> <tier>   tier 1 = reached from a vector or a\n"
            "#   hand-verified seed, tier 2/3 = heuristic (see docs/database.md)\n"
            "# jumptable <range> ...  16-bit code pointers read by the dispatch at site= (minus1: the byte before,\n"
            "#   as RTS takes it)\n"
            "# immptr <site> <target>  the immediate at <site> is the low word of the code address <target>\n"
            "#   (minus1: of the byte before it)\n")
    if t.services:
        head += "# copargs <COP or BRK> +<n> ...  n bytes of parameters behind it; addresses among them at these offsets\n"
    lines = {}
    other = {}                  # (file, its run bank, the banks its code runs in) -> [range]
    wrong = []                  # jumps in code that runs at another place of its bank (other_view)
    for (s, e, m, x, tier, _st, reg) in code_ranges(t, img, database):
        cs = canon(s)
        if reg is None:
            warns.append("code at %s is outside every range of db/modules.txt" % fa(cs))
            continue
        ce = cs + (e - s)
        if ce > reg.end:
            warns.append("code range %s-%s crosses the end of %s" % (fa(cs), fa(ce), reg.path))
        lines.setdefault(reg.module, []).append((cs, "code %s-%s m%d x%d t%d" % (
            fa(cs), fa(ce), 8 if m else 16, 8 if x else 16, tier)))
        starts = [o for o in range(s, e) if t.kind[o] == 1]
        wrong += [o for o in starts if img[o] in BANK_JUMPS and other_view(o, t.ibank[o]) and o not in t.anybank]
        banks = set(t.ibank.get(o) for o in starts if o not in t.anybank and not other_view(o, t.ibank[o]))
        if s < M.size and banks and banks != {reg.run}:
            other.setdefault((reg.path, reg.run, ",".join("%02X" % b for b in sorted(banks))), []).append((cs, ce))
    for (path, run, banks), rs in sorted(other.items()):
        warns.append("%s has run=%02X, but %d code range(s) of it run in bank(s) %s: %s%s; cut the file there, and give each part its bank" % (
            path, run, len(rs), banks, " ".join("%s-%s" % (fa(a), fa(b)) for a, b in rs[:4]), " ..." if len(rs) > 4 else ""))
    for o in wrong:
        warns.append("the code at %s runs in bank %02X, at another address, and jumps there with 16 bits: the source has the target in bank %02X. "
                     "`anybank` says that this is right" % (fa(canon(o)), t.ibank[o], canon(o) >> 16))
    for site, (tab, ents, is_call) in sorted(t.tables.items()):
        if not ents:
            continue
        o = to_off(tab)
        if o is None:
            continue
        cs = canon(o)
        reg = database.region_at(cs)
        if reg is None:
            warns.append("jump table at %s is outside every range of db/modules.txt" % fa(cs))
            continue
        sm, sx = min(t.iflags[site])
        lines.setdefault(reg.module, []).append((cs, "jumptable %s-%s site=%s bank=%02X m%d x%d%s" % (
            fa(cs), fa(cs + 2 * len(ents)), fa(canon(site)), tab >> 16, 8 if sm else 16, 8 if sx else 16,
            " call" if is_call else "")))
    rets = set(e[0] for e in t.diag["push_ret_trick"])
    for (s, e, bank, m, x, less, sites, _targets, size, func) in getattr(t, "codetables", ()):
        cs = canon(to_off(s))
        reg = database.region_at(cs)
        if reg is None:
            warns.append("code table at %s is outside every range of db/modules.txt" % fa(cs))
            continue
        call = any(to_off(a) in set(map(to_off, rets)) for a in sites)
        lines.setdefault(reg.module, []).append((cs, "jumptable %s-%s%s%s m%d x%d%s%s%s" % (
            fa(cs), fa(cs + (e - s)), " site=" + ",".join(fa(canon(to_off(a))) for a in sites) if sites else "", " ptr24" if size == 3 else " bank=%02X" % bank,
            8 if m else 16, 8 if x else 16, " minus1" if less else "", " call" if call else "", "" if func else " entry")))
    named = getattr(t, "told_jumps", ())
    for (site, target, slot, how) in getattr(t, "immptrs", ()):
        if site in named:
            continue                                        # a `ptrimm` line links it already
        cs = canon(site)
        reg = database.region_at(cs)
        if reg is not None:
            lines.setdefault(reg.module, []).append((cs, "immptr %s %s%s%s%s" % (
                fa(cs), fa(canon(to_off(target))), "" if slot is None else " slot=$%04X" % slot,
                "" if img[site + 1] | img[site + 2] << 8 == target & 0xFFFF else " minus1", "" if how is None else how.text())))
    for off, (size, code, data, returns, banks) in sorted(t.copargs.items()):
        cs = canon(off)
        reg = database.region_at(cs)
        if (size or not returns) and reg is not None:
            kinds = {}                          # those of another bank than that of the program: code16@C1=
            for kind, fs in (("code", code), ("ptr", data)):
                for w in (2, 3):
                    for (at, n) in fs:
                        if n == w:
                            kinds.setdefault("%s%d%s" % (kind, 8 * w, "@%02X" % banks[at] if at in banks else ""), []).append(str(at))
            fields = "".join(" %s=%s" % (k, ",".join(v)) for k, v in kinds.items())
            lines.setdefault(reg.module, []).append((cs, "copargs %s +%d bank=%02X%s%s" % (
                fa(cs), size, t.ibank.get(off, cs >> 16), fields, "" if returns else " end")))
    for mod in database.module_names():
        body = [l for (_, l) in sorted(lines.get(mod, []))]
        per[mod] = head + "\n".join(body) + ("\n" if body else "")
    return per, warns


def set_run_banks(t, database):
    """Write run=BB in db/modules.txt where all the code of a file runs in one bank and the file says
    another. -> number of lines changed."""
    banks = {}
    for o in range(M.size):
        if t.kind[o] == 1:
            reg = database.region_at(canon(o))
            if reg is not None and reg.image == "rom" and not other_view(o, t.ibank.get(o)):
                banks.setdefault(reg, set()).add(t.ibank.get(o))
    want = {reg: next(iter(b)) for reg, b in banks.items() if len(b) == 1 and b != {reg.run} and None not in b}
    if not want:
        return 0
    path = os.path.join(database.dir, "modules.txt")
    with open(path, encoding="utf-8") as f:
        lines = f.read().split("\n")
    for reg, bank in sorted(want.items(), key=lambda kv: -kv[0].line):
        entry, hash_, note = lines[reg.line - 1].partition("#")
        words = [w for w in entry.split() if not w.startswith("run=")]
        first = []
        cut = reg.start & 0xFF0000 | 0x8000
        if reg.start & 0xFFFF < 0x8000 and cut < reg.end and not M.whole_bank(bank):      # that bank shows the upper half only
            stem, ext = os.path.splitext(words[2])
            first = ["%s-%s  %s  %s_lo%s" % (fa(reg.start), fa(cut), words[1], stem, ext)]
            words[0], words[2] = "%s-%s" % (fa(cut), words[0].split("-")[1]), "%s_hi%s" % (stem, ext)
        if bank != reg.start >> 16:
            words.insert(3, "run=%02X" % bank)
        lines[reg.line - 1:reg.line] = first + ["  ".join(words) + ("   #" + note if hash_ else "")]
        print("  %s: %s%s" % (words[2], "run=%02X" % bank, " (the bank is two files now)" if first else ""))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    return len(want)


def summary(t, img):
    n1 = sum(1 for o in range(M.size) if t.kind[o] and t.tier[o] == 1)
    n2 = sum(1 for o in range(M.size) if t.kind[o] and t.tier[o] == 2)
    n3 = sum(1 for o in range(M.size) if t.kind[o] and t.tier[o] >= 3)
    ov = sum(1 for o in range(M.size, len(t.kind)) if t.kind[o])
    multi = sum(1 for o, fl in t.iflags.items() if len(fl) > 1)
    return ("code bytes in ROM: %d (tier 1 %d, tier 2 %d, tier 3 %d); overlay %d; instructions %d; "
            "reached in more than one M/X state %d; operand-width conflicts %d; jump tables %d (%d entries)" % (
                n1 + n2 + n3, n1, n2, n3, ov, len(t.iflags), multi, len(t.diag["flag_conflict"]),
                sum(1 for v in t.tables.values() if v[1]), sum(len(v[1]) for v in t.tables.values())))


def recorded_bytes(database):
    """ROM bytes of the `code` lines of db/modules/*/code.txt."""
    total = 0
    for mod in database.module_names():
        try:
            with open(os.path.join(database.dir, "modules", mod, "code.txt"), encoding="utf-8") as f:
                for line in f:
                    if line.startswith("code "):
                        s, e = c816.parse_range(line.split()[1])
                        if (s >> 16) not in (0x7E, 0x7F):
                            total += e - s
        except OSError:
            pass
    return total


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("--check", action="store_true", help="report differences, write nothing")
    ap.add_argument("--module", metavar="NAME", help="rewrite only this module's code.txt")
    ap.add_argument("--out", metavar="DIR", help="write the code maps under DIR instead")
    ap.add_argument("--set-run", action="store_true", help="also write run=BB in db/modules.txt")
    ap.add_argument("--accept-drop", action="store_true", help="write a map that has much less code than the recorded one")
    ap.add_argument("-v", action="store_true", help="list every seed")
    args = ap.parse_args(argv)
    accept, check, verbose, only, outdir = args.accept_drop, args.check, args.v, args.module, args.out
    t0 = time.time()
    database = dbmod.DB(load_code=False)
    errors = [p for p in database.problems if p.sev == "error"]
    for p in errors:                        # a line that was not understood is a seed that is missing
        print(p)
    img = load_image(database)
    t, bad_seeds = run_trace(img, database, verbose)
    if args.set_run and not check and set_run_banks(t, database):
        database = dbmod.DB(load_code=False)
    per, warns = render(t, img, database)
    print(summary(t, img))
    for k in DAMAGE_KEYS:
        for e in t.diag[k][:20]:
            print("  %s: %s" % (k, diag_text(k, e)))
    for (pc, m, x, ctx) in t.badlog[:20]:
        o = to_off(pc)
        known = t.services.get((img[o], img[o + 1])) or t.services.get((img[o], None))
        print("  bad opcode at %s (m%d x%d): %s%s" % (fa(pc), 8 if m else 16, 8 if x else 16, OPS[img[o]][0],
              " $%02X, and no line for it in db/seeds.txt fits what follows it" % img[o + 1] if known else ""))
    # code behind a call that does not decode is left out without damage: say where, it is often the best pointer
    # to what is missing (parameters behind the call, a routine that does not return, a wrong width)
    stuck = {}
    for e in t.diag["ret_rejected"]:
        if t.kind[to_off(e[0])] != 1:
            stuck.setdefault(e[2], []).append(e[0])
    if stuck:
        print("  not followed: the code after %d call(s), because of what comes at" % len(set(a for v in stuck.values() for a in v)))
        for at, calls in sorted(stuck.items(), key=lambda kv: (-len(set(kv[1])), kv[0]))[:20]:
            o = to_off(at)
            print("    %s %s (%d call(s), such as the one before %s)" % (
                fa(canon_or(at)), "" if o is None else OPS[img[o]][0] + (" $%02X" % img[o + 1] if img[o] in (0x00, 0x02) else ""),
                len(set(calls)), fa(canon_or(calls[0]))))
    for (site, target, at) in sorted(set(t.diag["table_entry_left"]))[:20]:
        if t.kind[to_off(target)] != 1:
            print("  jump table of %s: the entry %s was not followed, because of what comes at %s" % (
                fa(canon(site)), fa(target), fa(canon_or(at))))
    if any(img[to_off(b[0])] in (0x00, 0x02) for b in t.badlog):
        print("  (if the game calls its BRK or COP handler on purpose, `lda #n : cop #0`: `cop any 0` or `brk any 0` in db/seeds.txt)")
    for (site, target) in sorted(t.immslot_rejected):
        if t.kind[to_off(target)] != 1:
            print("  immslot: value at %s (%s) does not decode as code; left as a number" % (fa(canon(site)), fa(target)))
    why = {"damage": "leads to a bad opcode, an overlap or a width conflict",
           "notcode": "is not traced: it starts in a notcode range (rejected)",
           "operand": "is not traced: it points into the operand of a traced instruction"}
    for (a, path, line, reason) in bad_seeds:
        print("  seed %s (%s:%d) %s" % (fa(a), os.path.relpath(path, dbmod.ROOT), line, why[reason]))
    for w in warns:
        print("  warning:", w)
    old_n, new_n = recorded_bytes(database), sum(1 for k in t.kind[:M.size] if k)
    lost = t.noreturn_calls()
    if lost:
        print("  not followed: the code after %d call(s) of %d routine(s) that never return as far as the trace sees: python tools/dis/dispatch.py lists them" % (
            len(set(a for a, _c in lost)), len(set(c[0] for _a, c in lost))))
    limit = gameprofile.current().max_drop
    dropped = new_n < old_n * (1 - limit / 100)
    if dropped:
        print("CODE LOST: %d code bytes are traced, the recorded map has %d (%.1f%% less; the limit is %g%%, "
              "[trace] max_drop in game.toml)" % (new_n, old_n, 100 * (old_n - new_n) / old_n, limit))
        for e in t.diag["ret_rejected"][:10]:
            print("  the code at %s, after a call of %s, was not followed: %s does not decode" % (
                fa(canon_or(e[0])), fa(canon_or(e[1])), fa(canon_or(e[2]))))
        if len(t.diag["ret_rejected"]) > 10:
            print("  ... %d such calls in all" % len(t.diag["ret_rejected"]))
        if not check and not accept and not outdir:
            print("nothing written; if the loss is intended: --accept-drop")
            return 1
    changed = []
    mapped = set(r.module for r in database.regions)
    # a directory without a range in db/modules.txt (it may hold RAM names or structs) has no code map
    leftover = lambda mod, text: mod not in mapped and not map_lines(text)
    for mod, text in per.items():
        base = outdir if outdir else os.path.join(database.dir, "modules")
        path = os.path.join(base, mod, "code.txt")
        ref = os.path.join(database.dir, "modules", mod, "code.txt")
        try:
            with open(ref, "r", encoding="utf-8") as f:
                old = f.read()
        except OSError:
            old = None
        # with --check a comment does not count: a newer kit may word the header differently. No file is as good as one
        # without a line
        if ((map_lines(old) or []) != map_lines(text)) if check else old != text and not (old is None and leftover(mod, text)):
            changed.append(mod)
        if check or (only and mod != only):
            continue
        if leftover(mod, text):
            if not outdir and old is not None:
                os.remove(ref)
                try:
                    os.rmdir(os.path.dirname(ref))
                except OSError:
                    pass
            continue
        if outdir or old != text:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
    if changed:
        verb = "would change" if check else "changed"
        print("code map %s for: %s" % (verb, ", ".join(changed)))
        if only and not check:
            others = [m for m in changed if m != only]
            if others:
                print("not written (other modules; run the full trace.py): %s" % ", ".join(others))
    else:
        print("code map unchanged")
    from snesdis.trace import dispatch
    for line in dispatch.summary_lines(t, img, database):
        print(line)
    print("trace time %.1fs" % (time.time() - t0))
    if t.badlog or any(t.diag[k] for k in DAMAGE_KEYS) or (dropped and not accept):
        return 1
    return 1 if (check and changed) else 0


def diag_text(kind, entry):
    """One line of t.diag: an address, then what belongs to it."""
    if kind == "overlap":
        pc, m, x = entry
        return "%s (m%d x%d)" % (fa(canon_or(pc)), 8 if m else 16, 8 if x else 16)
    if kind == "bank_conflict":                  # (address it runs at, bank of the first trace)
        return "%s runs in bank %02X and in bank %02X" % (fa(canon_or(entry[0])), entry[1], entry[0] >> 16)
    return " ".join(fa(canon_or(v)) if isinstance(v, int) else str(v) for v in entry)


def canon_or(v):
    o = to_off(v)
    return canon(o) if o is not None else v
