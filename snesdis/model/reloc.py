#!/usr/bin/env python3
"""Derive register contexts (and other generated relocation data) from the code map.

    python tools/dis/reloc.py                 rewrite db/modules/*/context.auto.txt
    python tools/dis/reloc.py --check         report what would change, write nothing
    python tools/dis/reloc.py --stats         also print known/unknown/conflict counts per module
    python tools/dis/reloc.py --why ADDR      where D and DB (and the window of an SA-1 cartridge) stop being known for the routine at ADDR
    python tools/dis/reloc.py --romread FILE  also tables at a bank start, from the emulator's ROM read log
    python tools/dis/reloc.py --cov           also the banks the merged coverage saw pointers read from

Inputs : the code map (db/modules/*/code.txt), db/seeds.txt (`entry`, `ijump` lines), hand-written
         context.txt ranges that start at a routine entry (taken as that routine's entry state).
Output : db/modules/<module>/context.auto.txt -- D and DB per run of instructions, in the syntax of
         context.txt. Hand-written context.txt always wins over it (docs/database.md).

Run it after the code map or the entry contexts change (trace.py, new `entry` lines, a context.txt
entry at a routine start). The propagation crosses modules, so it always rewrites every module.
See toolkit/snesdis/model/regs.py for the method.
"""
import os
import re
import time
import collections

from snesdis import cli
from snesdis import c816
from snesdis.codec import registry as codecreg
from snesdis import profile as gameprofile
from snesdis.c816 import OPS, to_off, canon, fa, parse_addr
from snesdis.mapping import M
from snesdis import db as dbmod
from snesdis.trace import run as tracemod
from snesdis.model import analysis
from snesdis.model import cpu
from snesdis.model import packed
from snesdis.model import regs
from snesdis.model import ptrs

ROOT = dbmod.ROOT

AUTO_CTX = "context.auto.txt"
AUTO_OPS = "operands.auto.txt"
AUTO_DATA = "data.auto.txt"
HEAD_DATA = ("# Pointer fields derived by tools/dis/reloc.py (toolkit/snesdis/model/ptrs.py) -- do not edit.\n"
             "# Words/longs inside data or codec ranges that the generator writes as label references.\n")
HEAD_OPS = ("# Operand expressions derived by tools/dis/reloc.py (toolkit/snesdis/model/ptrs.py) -- do not edit.\n"
            "# A hand-written operands.txt line for the same address always wins. After `#`: the evidence.\n")
HEAD = ("# Register contexts derived by tools/dis/reloc.py -- do not edit; generated from the code map.\n"
        "# Hand-written context.txt in this directory always wins over these lines.\n"
        "# D=frame-$0D: direct page is the routine's stack frame (D = S at routine entry - $0D).\n")
HEAD_SA1 = ("# cpu=: the SA-1 runs this code, alone or as well as the main processor (python tools/snesdis.py cpu); WIN=: its block of BW-RAM at $6000.\n")


def entry_asserts(database, prog):
    """{entry offset: {"D": v, "DB": v, "WIN": v}} from `entry` lines and hand-written context.txt ranges that
    start at an instruction."""
    out = {}
    for c in database.contexts:
        if getattr(c, "auto", False):
            continue
        o = to_off(c.start)
        if o is None or o not in prog.insn:
            continue
        for key in regs.KEYS:
            raw = c.regs.get(key)
            if raw is None:
                continue
            try:
                out.setdefault(o, {})[key] = c816.parse_num(raw)
            except ValueError:
                pass
    for (a, rg) in [(ip.target, ip.regs) for ip in database.immptrs if ip.regs] + [e[:2] for e in database.entries]:
        o = to_off(a)
        if o is not None and o in prog.insn:
            out.setdefault(o, {}).update(rg)
    return out


def compute(database=None):
    database = database or dbmod.DB()
    img = tracemod.load_image(database)
    prog = analysis.Program(img, database)
    rc = regs.RegContexts(prog, entry_asserts(database, prog), 
                          [to_off(e[0]) for e in database.entries] + [to_off(ip.target) for ip in database.immptrs if ip.regs])
    rc.run()
    return database, prog, rc


def fmt(key, v):
    if v[0] == "const":
        return "%s=$%04X" % (key, v[1]) if key == "D" else "%s=$%02X" % (key, v[1])
    if v[0] == "frame":
        k = v[1]
        return "D=frame" if k == 0 else ("D=frame-$%02X" % -k if k < 0 else "D=frame+$%02X" % k)
    return None


def render(database, prog, rc):
    per = collections.defaultdict(list)
    for reg in prog.regions:
        cur = None                                   # [start off, end off, text]
        i0 = __import__("bisect").bisect_left(prog.insn_offs, reg.off)
        for off in prog.insn_offs[i0:]:
            if off >= reg.offend:
                break
            ins = prog.insn[off]
            parts = [p for p in (fmt("D", rc.d.get(off, ("unknown",))), fmt("DB", rc.db.get(off, ("unknown",)))) if p]
            if rc.owners is not None:
                win, who = fmt("WIN", rc.win.get(off, ("unknown",))), rc.owners.of.get(off)
                parts += ([win] if win else []) + (["cpu=" + cpu.NAMES[who]] if who else [])
            text = " ".join(parts)
            if cur is not None and cur[1] == off and cur[2] == text:
                cur[1] = off + ins.ln
                continue
            if cur is not None and cur[2]:
                per[reg.module].append(cur)
            cur = [off, off + ins.ln, text]
        if cur is not None and cur[2]:
            per[reg.module].append(cur)
    out = {}
    for mod in database.module_names():
        lines = [HEAD if rc.owners is None else HEAD + HEAD_SA1]
        for (s, e, text) in per.get(mod, ()):
            cs = canon(s)
            lines.append("%s-%s %s\n" % (fa(cs), fa(cs + (e - s)), text))
        out[mod] = "".join(lines)
    return out


def previous_runtime_lines(database):
    out = []
    for mod in database.module_names():
        path = os.path.join(database.dir, "modules", mod, AUTO_OPS)
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            for line in f:
                if "# banktable runtime" not in line:
                    continue
                head, why = line.rstrip("\n").split("  # ", 1)
                a, expr = head.split(None, 1)
                o = to_off(parse_addr(a))
                if o is not None:
                    out.append((o, expr, why))
    return out


def render_operands(database, prog, found):
    per = collections.defaultdict(list)
    for site, (expr, why) in sorted(found.items()):
        if canon(site) in database.operands and canon(site) not in database.operands_auto:
            continue                                  # a hand-written override wins
        per[prog.region_of(site).module].append("%s %s  # %s\n" % (fa(canon(site)), expr, why))
    out = {}
    for mod in database.module_names():
        out[mod] = HEAD_OPS + "".join(per.get(mod, ()))
    return out


def codec_pointer_fields(prog):
    """Pointers inside codec ranges that the codec itself writes from labels (its text form
    rebuilds them), so they must follow the link: [(image offset, n fields, size, type as in data.auto.txt, why)]."""
    rom = gameprofile.current().read_rom()
    runs = []
    length = {canon(o): e - o for (o, e, _a) in prog.assets}
    for (a, t, why, *form) in sorted(codecreg.current().pointer_fields(rom), key=lambda f: f[0]):
        form = form[0] if form else "ptr16"
        end = ""
        if isinstance(t, tuple):                                   # (start of a codec range, offset in it), as in edited_fields
            if not 0 <= t[1] <= length.get(t[0], -1):
                raise SystemExit("codec pointer field %s (%s): %s+$%X is no place in a codec range" % (fa(a), why, fa(t[0]), t[1]))
            end = " end" if t[1] == length[t[0]] else ""
            t = t[0] + t[1]
        try:
            size, own = packed.read(form)
        except ValueError:
            raise SystemExit("codec pointer field %s (%s): unknown form %r (want %s)" % (fa(a), why, form, packed.WANT))
        o = to_off(a)
        if o is None:
            continue
        if size == 2:
            form = "ptr16%s bank=%02X" % (end, (t - bool(end)) >> 16)
        else:
            v = int.from_bytes(prog.img[o:o + 3], "little")       # the image: a field of a packed program is not in the ROM
            is_ = packed.address(v, own) if own else M.with_base(v) if to_off(v) is None and gameprofile.current().bank_without_base else v
            if is_ is None or to_off(is_) != to_off(t):
                raise SystemExit("codec pointer field %s (%s): the %s holds $%06X there, which as %s is not %s" % (
                    fa(a), why, "ROM" if o < M.size else "unpacked program", v, form, fa(t)))
            form = form.replace("ptr24", "ptr24" + end)
        if runs and runs[-1][0] + size * runs[-1][1] == o and runs[-1][2:] == [size, form, why]:
            runs[-1][1] += 1
        else:
            runs.append([o, 1, size, form, why])
    return runs


def trim_tables(tables, first_target={}):
    """Tables found from the code are read as far as their entries are plausible, which can run into the
    next table. A table ends where another one begins, unless both read the same entries (same bank,
    in step). Code that reads the middle of a table makes a second one there; it ends where the whole one ends, at
    the first thing the whole one points at. {offset: (entries, bank, why)}; first_target: {offset: offset}"""
    starts = sorted(tables)
    for i, a in enumerate(starts):
        n, bank, why = tables[a]
        for b in starts[:i]:
            stop = first_target.get(b)
            if stop is not None and a < min(stop, b + 2 * tables[b][0]) and tables[b][1] == bank and (a - b) % 2 == 0:
                n = min(n, (stop - a) // 2)
        tables = {**tables, a: (n, bank, why)}
    out = {}
    for i, a in enumerate(starts):
        n, bank, why = tables[a]
        for b in starts[i + 1:]:
            if b >= a + 2 * n:
                break
            if (b - a) % 2 or tables[b][1] != bank:
                n = (b - a) // 2
                break
        if n:
            out[a] = (n, bank, why)
    return out


def without(database, tables, size):
    """The tables found from the code, {offset: (entries, ..)}, without the entries in a `notptr` range; the rest
    of such a table stays, before and behind it. -> (tables, the lines that kept something out)"""
    out, used = {}, set()
    for to, (n, *more) in tables.items():
        bars = [(o, o + e - a, (f, l)) for (a, e, f, l) in database.notptrs for o in (to_off(a),) if o is not None and o < to + n * size and to < o + e - a]
        used.update(line for (_o, _z, line) in bars)
        start = None
        for i in range(n + 1):
            o = to + i * size
            free = i < n and not any(a < o + size and o < z for (a, z, _line) in bars)
            if free and start is None:
                start = o
            elif not free and start is not None:
                k = (o - start) // size
                if start not in out or out[start][0] < k:
                    out[start] = (k, *more)
                start = None
    return out, used


def undeclared(database, tables):
    """The tables found from the code, without those that begin at an entry of a `codetable`, or of a `ptrfield` line with
    `stride`: the declared one has the true length, and the words between its entries are no addresses."""
    entries = {o for (s, e, *more) in database.codetables for size in (more[7],) for o in range(to_off(s), to_off(s) + e - s, size)}
    lines = collections.defaultdict(list)
    for (a, size, _bank, path, n, _form) in database.ptrfield_seeds:
        lines[path, n].append((to_off(a), size))
    for fields in lines.values():
        if len(fields) > 1 and None not in fields[0] and fields[1][0] != sum(fields[0]):
            entries.update(o for o, _size in fields)
    return {to: t for to, t in tables.items() if to not in entries}


def render_tables(database, prog, tables, tables24, extra=()):
    per = collections.defaultdict(list)
    rows = [(to, "%s +$%X ptr16 bank=%02X  # %s\n" % (fa(canon(to)), 2 * n, bank, why)) for to, (n, bank, why) in tables.items()]
    rows += [(to, "%s +$%X %s  # %s\n" % (fa(canon(to)), size * n, form, why)) for (to, n, size, form, why) in extra]
    rows += [(to, "%s +$%X ptr24  # %s\n" % (fa(canon(to)), 3 * n, why)) for to, (n, why) in tables24.items()]
    # a data-flow table that lies inside a codec feed run of the same bank says nothing new
    feed = [(to, to + 2 * n, int(form[-2:], 16)) for (to, n, size, form, _w) in extra if size == 2]
    rows = [r for r in rows[:len(tables)] if not any(
        a <= r[0] and r[0] + 2 * tables[r[0]][0] <= e and tables[r[0]][1] == b for (a, e, b) in feed)] + rows[len(tables):]
    runs = []                    # consecutive fields of one seed line become one row
    left = {}
    for (a, size, bank, file, line, lin) in database.ptrfield_seeds:
        to = to_off(a)
        if isinstance(bank, tuple):                 # bankat=+N: the entry's own bank byte
            bo = to_off(a + bank[1])
            bank = prog.img[bo] if bo is not None else None
            t = None if bank is None or to is None else to_off(bank << 16 | prog.img[to] | prog.img[to + 1] << 8)
            if t is None or t >= M.size or prog.region_of(t) is None:
                left.setdefault((file, line), []).append(a)     # an entry without an address
                continue
        if to is None or prog.region_of(to) is None:
            continue
        end = " end" if a in database.ptr_ends else ""
        if runs and runs[-1][1:5] == [size, bank, file, line] and runs[-1][0] + runs[-1][5] == to and \
                prog.region_of(runs[-1][0]) is prog.region_of(to):
            runs[-1][5] += size
            continue
        runs.append([to, size, bank, file, line, size, lin, end])
    for (file, line), lst in left.items():
        prog.problem("warning", "%d field(s) of the bankat= line are no ROM address and stay numbers (first: %s)" % (len(lst), fa(lst[0])), file, line)
    for (to, size, bank, file, line, n, lin, end) in runs:
        rows.append((to, "%s +$%X %s%s%s  # ptrfield, %s:%d\n" % (
            fa(canon(to)), n, "ptr16" if size == 2 else "ptr24", end, " bank=%02X" % bank if bank is not None else "" if lin is None else " " + packed.describe(lin),
            os.path.basename(file), line)))
    for to, line in sorted(rows):
        per[prog.region_of(to).module].append(line)
    return {mod: HEAD_DATA + "".join(per.get(mod, ())) for mod in database.module_names()}


def counts(prog, rc, by_module=False):
    """Instructions with a DP operand (D) and with an absolute data operand (DB): known / ..."""
    res = collections.defaultdict(collections.Counter)
    for off in prog.insn_offs:
        ins = prog.insn[off]
        mode = OPS[ins.op][1]
        mod = prog.region_of(off).module if by_module else "all"
        if mode in analysis.DP_MODES:
            res[mod]["D " + rc.d.get(off, ("unknown",))[0]] += 1
        elif mode in analysis.ABS_MODES and ins.op not in (0x20, 0x4C, 0xF4):
            res[mod]["DB " + rc.db.get(off, ("unknown",))[0]] += 1
    return res


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("--check", action="store_true", help="report what would change, write nothing")
    ap.add_argument("--stats", action="store_true", help="also print known/unknown/conflict counts per module")
    ap.add_argument("--why", metavar="ADDR", help="where D and DB stop being known for the routine at ADDR")
    ap.add_argument("--romread", metavar="FILE", help="ROM read log of the emulator: tables at a bank start")
    ap.add_argument("--cov", action="store_true", help="use the banks the merged coverage saw pointers read from")
    args = ap.parse_args(argv)
    check = args.check
    t0 = time.time()
    database, prog, rc = compute()
    known = len(prog.problems)                      # what lint reports as well
    if args.why:
        a = to_off(parse_addr(args.why))
        r = prog.routine_of(a) if a not in rc.sym else a
        for i, name in enumerate(regs.KEYS[:2 if rc.owners is None else 3]):
            print("%s: entry value %s" % (name, rc.entry.get(r, "???")[i]))
            for (o, why, s, stk) in rc.explain(r, i):
                print("  %s %s" % (fa(canon(o)), why))
        return 0
    per = render(database, prog, rc)
    rr_path = args.romread or gameprofile.current().env("ROMREAD")
    fnd = ptrs.Finder(prog, rc, ptrs.load_coverage(ROOT) if args.cov else None,
                      ptrs.load_romread(rr_path) if rr_path else None)
    found = fnd.run()
    if not rr_path:
        # runtime-derived lines cannot be recomputed without the read log: keep the committed ones
        for (site, expr, why) in previous_runtime_lines(database):
            if site not in found:
                found[site] = (expr, why)
                fnd.why[why.split()[0]] += 1
    opers = render_operands(database, prog, found)
    tables, used = without(database, undeclared(database, trim_tables(fnd.tables, fnd.first_target)), 2)
    tables24, used24 = without(database, undeclared(database, fnd.tables24), 3)
    for (a, e, path, n) in database.notptrs:
        if (path, n) not in used | used24:
            prog.problem("warning", "notptr %s-%s: nothing is taken for a table of pointers there" % (fa(a), fa(e)), path, n)
    tabs = render_tables(database, prog, tables, tables24, codec_pointer_fields(prog))
    changed = []
    todo = [(mod, AUTO_CTX, text) for mod, text in per.items()] + [(mod, AUTO_OPS, text) for mod, text in opers.items()] + \
        [(mod, AUTO_DATA, text) for mod, text in tabs.items()]
    for mod, fname, text in todo:
        path = os.path.join(database.dir, "modules", mod, fname)
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = f.read()
        except OSError:
            old = None
        if old == text or (old is None and text in (HEAD_OPS, HEAD_DATA)):
            continue
        changed.append("%s/%s" % (mod, fname))
        if not check and os.path.isdir(os.path.dirname(path)):
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
    c = counts(prog, rc)["all"]
    nd = sum(v for k, v in c.items() if k.startswith("D "))
    nb = sum(v for k, v in c.items() if k.startswith("DB "))
    print("direct-page operands: %d; D known %d, stack frame %d, conflicting %d, unknown %d" % (
        nd, c["D const"], c["D frame"], c["D conflict"], c["D unknown"]))
    print("absolute data operands: %d; DB known %d, conflicting %d, unknown %d" % (
        nb, c["DB const"], c["DB conflict"], c["DB unknown"]))
    print("contexts %d (%d dropped continuation seeds, %d weak), %d analyses" % (
        len(rc.sym), len(rc.dropped), len(rc.weak), rc.rounds))
    if args.stats:
        for mod, c in sorted(counts(prog, rc, True).items()):
            print("  %-12s D %5d known %5d frame %4d unknown %4d conflict | DB %5d known %4d unknown %4d conflict" % (
                mod, c["D const"], c["D frame"], c["D unknown"], c["D conflict"],
                c["DB const"], c["DB unknown"], c["DB conflict"]))
    print("pointer immediates: %d (%s)" % (len(found), ", ".join("%s %d" % kv for kv in sorted(fnd.why.items()))))
    print("pointer tables: %d (%d entries)" % (len(fnd.tables), sum(t[0] for t in fnd.tables.values())))
    for p in prog.problems[known:]:
        print(p)
    print("%s %s" % ("would change:" if check else "changed:", ", ".join(changed) if changed else "nothing"))
    print("time %.1fs" % (time.time() - t0))
    return 0
