#!/usr/bin/env python3
"""Show code and cross-references from the database, as they will appear in the source.

    python tools/show.py <address|name> [-n LINES]
        A code address or routine name: the whole routine around it, with callers and callees.
        A data label / ROM data address: the data from there up to the next code, with who references it.
        A range (C0:1234-C0:1300, or C0:1234 +$CC): all that is in it, code and data.
        A RAM or hardware address or name ($1D01, 7E:A170, textPtr, INIDISP): who reads/writes it.
        A service of the game or its number (COP_WAIT, cop:C1, brk:03): its parameters and every call.
        A constant, or a number of a constant group (FLAG_X, StoryFlag=$1A2): the calls and operands that use it.
    python tools/show.py <address> --at         start exactly at the address, not at the routine start
    python tools/show.py --list <module>        routines of a module: address, size, callers, name
    python tools/show.py --modules              modules with their ranges and counts
    python tools/show.py --dp 12 [--module M]   instructions with direct-page operand $12
    python tools/show.py --refs <address|name>  only the cross-references
    python tools/show.py --unnamed <module>     routines still carrying an automatic name, most-called first, and
                                                numbers in service calls that could have a constant
    python tools/show.py --frame <routine>      stack-frame layout: prologue, offsets, names, uses (frames.txt)
    python tools/show.py --frames <module>      routines with frame operands: named / total, unnamed offsets
    python tools/show.py <address> --ram        an address of a program that runs from RAM (`overlay` in
                                                db/seeds.txt) is also game RAM: the RAM references;
                                                --program (or --boot): the program listing. Without either,
                                                a named RAM symbol shows the references and every other address
                                                the program, and both name the other command.

Margin of the listing:  address, `?`/`??` for heuristic code (tier 2/3), A/index width in
bits, the bytes. Addresses are canonical ROM addresses (C0-DF), the keys the database uses.
"""
import argparse
import bisect
import os
import re
import sys


from snesdis import c816
from snesdis.c816 import OPS, fa, canon, to_off, parse_addr
from snesdis.mapping import M
from snesdis import db as dbmod
from snesdis.trace import run as tracemod
from snesdis.model import analysis, cpu, services
from snesdis.source import gen
from snesdis.build import overlays
from snesdis import hardware

READS = {"LDA", "LDX", "LDY", "ADC", "SBC", "CMP", "CPX", "CPY", "AND", "ORA", "EOR", "BIT"}
WRITES = {"STA", "STX", "STY", "STZ"}
MODIFIES = {"INC", "DEC", "ASL", "LSR", "ROL", "ROR", "TSB", "TRB"}


def load():
    database = dbmod.DB()
    img = tracemod.load_image(database)
    prog = analysis.Program(img, database)
    g = gen.Generator(prog, None)
    g._prepare()
    return database, prog, g


def routine_label(prog, off):
    if prog.kind[off] != 1:
        # a reference that sits in data: name the data label it belongs to
        o = off
        while o >= 0 and off - o < 0x2000 and prog.kind[o] != 1:
            lab = prog.labels.get(o)
            if lab is not None:
                return lab.name if o == off else "%s+$%X" % (lab.name, off - o)
            o -= 1
        return fa(canon(off))
    r = prog.routine_of(off)
    if r is None:
        return fa(canon(off))
    lab = prog.labels.get(r)
    name = lab.name if lab else fa(canon(r))
    return name if r == off else "%s+$%X" % (name, off - r)


def margin(prog, off, text, first):
    if off is None or not first:
        return "%-34s%s" % ("", text)
    k = prog.kind[off]
    if k == 1:
        ins = prog.insn[off]
        tier = "?" * (ins.tier - 1) if ins.tier > 1 else ""
        raw = prog.img[off:off + ins.ln].hex().upper()
        call = prog.service_calls.get(off)
        if call is not None and call.end > off + 2:
            raw += "+%d" % (call.end - off - 2)
        return "%s%-2s %2d/%-2d %-8s  %s" % (fa(canon(off)), tier, 8 if ins.m else 16, 8 if ins.x else 16, raw, text)
    return "%s%-2s %-5s %-8s  %s" % (fa(canon(off)), "", "", "", text)


def listing(prog, g, start, end, maxlines):
    """Source lines for image offsets [start, end) of one region."""
    reg = prog.region_of(start)
    body = g.emit_region(reg)
    out = []
    pending = []
    seen_insn = set()
    # an address inside a data item: start at the item that contains it
    offs = [o for (o, _t) in body if o is not None and o <= start]
    if offs and offs[-1] < start:
        start = offs[-1]
    for (off, text) in body:
        if off is None:
            pending.append(text)
            continue
        if off < start:
            pending = []
            continue
        if off >= end:
            break
        for t in pending:
            out.append(margin(prog, None, t, False))
        pending = []
        is_item = not text.endswith(":") and not text.lstrip().startswith(";") and \
            not (text.startswith("@") and " = " in text) and \
            text.strip() not in (".a8", ".a16", ".i8", ".i16")
        first = is_item and off not in seen_insn
        if first:
            seen_insn.add(off)
        out.append(margin(prog, off, text, first))
        if len(out) >= maxlines:
            out.append("... (%d lines shown; -n to see more)" % maxlines)
            break
    return out


def call_with(prog, site):
    """The service call that has the byte at `site` among its parameters, or None."""
    starts = getattr(prog, "_call_starts", None)
    if starts is None:
        starts = prog._call_starts = sorted(prog.service_calls)
    i = bisect.bisect_right(starts, site) - 1
    c = prog.service_calls[starts[i]] if i >= 0 else None
    return c if c is not None and c.off + 2 <= site < c.end else None


def xrefs_rom(prog, off):
    """Who references image offset `off` (and the bytes of the same item)."""
    out = []
    for t in range(off, off + 4):
        if prog.anchor(t)[0] != off and t != off:
            continue
        for (site, kind) in prog.refs.get(t, ()):
            if prog.kind[site] == 1 or prog.kind[site] == 2:
                s = prog.insn_start(site)
                ins = prog.insn[s]
                out.append((s, kind, OPS[ins.op][0].lower()))
            else:
                c = call_with(prog, site)
                out.append((site, kind, "pointer") if c is None else (c.off, kind, c.form.name))
    for site in prog.override_refs().get(off, ()):
        if site in prog.insn:
            out.append((site, "operand", OPS[prog.insn[site].op][0].lower()))
    return sorted(set(out))


def print_xrefs(prog, off, limit=60):
    refs = xrefs_rom(prog, off)
    if not refs:
        print("; no static references")
        return
    print("; referenced from %d place(s):" % len(refs))
    for (site, kind, what) in refs[:limit]:
        print(";   %s  %-6s %-7s in %s" % (fa(canon(site)), kind, what, routine_label(prog, site)))
    if len(refs) > limit:
        print(";   ... %d more" % (len(refs) - limit))


def ram_xrefs(prog, key, size, is_hw):
    """Instructions whose memory operand resolves into [key, key+size)."""
    out = []
    for off in prog.insn_offs:
        ins = prog.insn[off]
        mode = OPS[ins.op][1]
        if mode in ("imp", "acc", "im", "ix", "i8", "r", "rl", "sr", "sry", "bm"):
            continue
        addr, assumed = prog.mem_address(ins)
        if addr is None:
            continue
        if is_hw:
            k = addr & 0xFFFF if (addr >> 16) & 0x7F < 0x40 else None
        else:
            k = prog.ram_key(addr)
        if k is None or not (key <= k < key + size):
            continue
        mn = OPS[ins.op][0]
        acc = "read" if mn in READS else "write" if mn in WRITES else "modify" if mn in MODIFIES else "other"
        out.append((off, acc, assumed, k - key))
    for c in [] if is_hw else prog.service_calls.values():      # an address among the parameters of a service
        for q, o in c.fields:
            a = services.address(prog, q, c, o) if q.addr and (q.size == 3 or q.bank is not None) and prog.param_target(o) is None else None
            k = prog.ram_key(a) if a is not None else None
            if k is not None and key <= k < key + size:
                out.append((c.off, "param", False, k - key))
    return sorted(out)


def show_ram(prog, g, key, size, name, is_hw, limit):
    refs = ram_xrefs(prog, key, size, is_hw)
    what = "hardware register" if is_hw else "RAM"
    print("; %s %s%s, %d byte(s): %d reference(s) with a known address" % (
        what, "$%04X" % key if is_hw else fa(key), " (%s)" % name if name else "", size, len(refs)))
    print("; (abs operands are assumed to see bank-0 RAM / I/O unless a DB context says otherwise;")
    print(";  direct-page operands count only where a D context is declared -- see --dp)")
    for (off, acc, assumed, delta) in refs[:limit]:
        ins = prog.insn[off]
        print("%s  %-6s %-28s in %s%s" % (fa(canon(off)), acc, g.insn_text(ins), routine_label(prog, off),
                                         "" if delta == 0 else "   (+%d)" % delta))
    if len(refs) > limit:
        print("... %d more (-n to see more)" % (len(refs) - limit))


def show_service(prog, g, forms, limit):
    """A service: what it takes and who calls it."""
    calls = [c for c in prog.service_calls.values() if (c.form.op, c.form.n) == (forms[0].op, forms[0].n)]
    print("; %s: %s, %d call(s)" % (forms[0].text, forms[0].name, len(calls)))
    for f in forms:
        print(";   " + services.signature(f))
    print_calls(prog, g, calls, limit)


def print_calls(prog, g, calls, limit):
    for c in calls[:limit]:
        print("%s  %s in %s%s" % (fa(canon(c.off)), "%-60s" % g.insn_text(prog.insn[c.off]), routine_label(prog, c.off),
                                  "   ; written as bytes: " + c.why if c.why else ""))
    if len(calls) > limit:
        print("... %d more (-n to see more)" % (len(calls) - limit))


def show_value(prog, g, group, value, name, limit):
    """A value of a constant group: the service calls that have it, and the operands that name its constant."""
    names = [c.name for c in prog.db.consts.values() if c.group == group and c.value == value]
    calls = services.uses_of(prog, group, value)
    print("; %s: $%X of %s, %d service call(s)" % (name or ", ".join(names) or "no constant", value, group, len(calls)))
    count = {}
    for c in calls:
        count[c.form.name] = count.get(c.form.name, 0) + 1
    if count:
        print(";   " + ", ".join("%s %d" % kv for kv in sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))))
    print_calls(prog, g, calls, limit)
    if names:
        word = re.compile(r"(?<![\w@:])(?:%s)(?!\w)" % "|".join(map(re.escape, names)))
        ops = [(o, t) for o, t in ((o, g.insn_text(prog.insn[o])) for o in prog.insn_offs if o not in prog.service_calls) if word.search(t)]
        if ops:
            print("; %d other operand(s) with its name:" % len(ops))
        for (o, t) in ops[:limit]:
            print("%s  %-60s in %s" % (fa(canon(o)), t, routine_label(prog, o)))


def resolve_service(prog, text):
    """-> ('service', [Form]) | ('value', group, value, name) | None."""
    forms = prog.db.forms
    m = re.match(r"(?i)^(cop|brk)[:\s]\s*#?\$?([0-9a-f]{1,2})$", text)
    if m:
        fs = forms.get((c816.SOFT_INTERRUPTS[m[1].lower()], int(m[2], 16)))
        return ("service", fs) if fs else None
    fs = next((fs for fs in forms.values() if fs[0].name == text), None)
    if fs:
        return "service", fs
    m = re.match(r"^([A-Za-z_]\w*)=(\$?[0-9A-Fa-f]+)$", text)
    if m and m[1] in {c.group for c in prog.db.consts.values()} | {q[0] for fs in forms.values() for f in fs for p in f.params for q in p.groups}:
        try:
            return "value", m[1], c816.parse_num(m[2]), None
        except ValueError:
            return None
    c = prog.db.consts.get(text)
    return ("value", c.group, c.value, c.name) if c is not None else None


def show_routine(prog, g, off, maxlines, exact):
    reg = prog.region_of(off)
    if prog.kind[off] == 2:
        off = prog.insn_start(off)
    if exact or prog.kind[off] != 1:
        start = off
        end = reg.offend
        if prog.kind[off] != 1:
            nxt = bisect.bisect_right(prog.insn_offs, off)
            # data: stop at the next code or after the requested number of lines
            end = min(reg.offend, prog.insn_offs[nxt] if nxt < len(prog.insn_offs) else reg.offend)
        lab = prog.labels.get(off)
        print("; %s%s   module %s   file %s" % (fa(canon(off)), "  " + lab.name if lab else "", reg.module, reg.path))
        print_xrefs(prog, off)
    else:
        start = prog.routine_of(off)
        if start is None:
            start = reg.off
        end = prog.routine_end(start)
        lab = prog.labels.get(start)
        ins_offs = [o for o in prog.insn_offs[bisect.bisect_left(prog.insn_offs, start):bisect.bisect_left(prog.insn_offs, end)]]
        tiers = sorted(set(prog.insn[o].tier for o in ins_offs))
        print("; routine %s   %s-%s (%d bytes, %d instructions)   module %s   file %s" % (
            lab.name if lab else "?", fa(canon(start)), fa(canon(end - 1) + 1), end - start, len(ins_offs), reg.module, reg.path))
        who = {prog.ctx["cpu"].get(o, cpu.MAIN) for o in ins_offs}
        if who - {cpu.MAIN}:
            print("; %s" % ("run by the SA-1" if who == {cpu.SA1} else "run by both processors" if who == {cpu.BOTH} else
                            "run by %s: python tools/snesdis.py cpu --why ADDRESS tells the parts apart" % " and ".join(
                                {cpu.MAIN: "the main processor", cpu.SA1: "the SA-1", cpu.BOTH: "both"}[w] for w in sorted(who))))
        if tiers and tiers != [1]:
            print("; trace tier %s: heuristic code (not reached from a vector by static tracing)" % "/".join(map(str, tiers)))
        callers = {}
        for (site, kind, what) in xrefs_rom(prog, start):
            callers.setdefault(routine_label(prog, site).split("+")[0], []).append((site, kind, what))
        if callers:
            print("; referenced by %d routine(s):" % len(callers))
            for name, lst in list(callers.items())[:40]:
                print(";   %-32s %s" % (name, ", ".join("%s %s" % (fa(canon(s)), w) for (s, k, w) in lst[:4]) +
                                        (" ..." if len(lst) > 4 else "")))
            if len(callers) > 40:
                print(";   ... %d more" % (len(callers) - 40))
        else:
            print("; no static references (reached through a pointer, a table not yet typed, or not at all)")
        callees = {}
        for o in ins_offs:
            ins = prog.insn[o]
            if ins.tgt is not None and ins.op in (0x20, 0x22, 0x4C, 0x5C, 0x80, 0x82) and not (start <= ins.tgt < end):
                tl = prog.labels.get(prog.anchor(ins.tgt)[0])
                callees.setdefault(tl.name if tl else fa(canon(ins.tgt)), OPS[ins.op][0].lower())
        if callees:
            print("; calls/jumps to: %s" % ", ".join("%s (%s)" % (n, w) if w not in ("jsr", "jsl") else n
                                                       for n, w in callees.items()))
        # other labels inside the routine that are referenced from outside it
        for o in ins_offs[1:]:
            l2 = prog.labels.get(o)
            if l2 is not None and not l2.cheap:
                ext = [r for r in xrefs_rom(prog, o) if not (start <= r[0] < end)]
                if ext:
                    print("; %s is entered from outside: %s" % (l2.name, ", ".join(fa(canon(r[0])) for r in ext[:6])))
    lines = listing(prog, g, start, end, maxlines)
    for line in lines:
        print(line)
    if end < reg.offend and not (lines and lines[-1].startswith("... (")):
        kind = "code" if prog.kind[end] == 1 else "data"
        if kind == "data" or prog.kind[start] != 1:
            print("; ends here: %s at %s (a range shows both: python tools/show.py %s-%s)" % (kind, fa(canon(end)), fa(canon(start)), fa(canon(reg.offend - 1) + 1)))


def show_range(prog, g, start, end, maxlines):
    """Everything in [start, end), one file after the other."""
    while start < end:
        reg = prog.region_of(start)
        if reg is None:
            print("; %s is in no file of db/modules.txt" % fa(canon(start)))
            return
        stop = min(end, reg.offend)
        print("; %s-%s   module %s   file %s" % (fa(canon(start)), fa(canon(stop - 1) + 1), reg.module, reg.path))
        lines = listing(prog, g, start, stop, maxlines)
        for line in lines:
            print(line)
        maxlines -= len(lines)
        if maxlines <= 0:
            if stop < end and not lines[-1].startswith("... ("):
                print("... (-n to see more)")
            return
        start = stop


def resolve_range(prog, text, size=None):
    """`A-B`, or A with the size `+N`: -> (start, end) as image offsets, or None. A and B: addresses or labels."""
    first, dash, last = text.partition("-")
    if size is None and not dash or size is not None and (dash or not size.startswith("+")):
        return None
    a = resolve(prog, first, False)
    b = resolve(prog, last, False) if dash else None
    try:
        n = c816.parse_num(size[1:]) if size is not None else None
    except ValueError:
        return None
    if a is None or a[0] != "rom":
        return None
    if dash and b is None:                      # the end of the last bank is the address of no byte
        try:
            o = to_off(parse_addr(last) - 1)
        except ValueError:
            return None
        b = None if o is None else ("rom", o + 1)
    if n is None and (b is None or b[0] != "rom"):
        return None
    end = a[1] + n if n is not None else b[1]
    return (a[1], end) if a[1] < end <= prog.n else None


def resolve(prog, text, ram_first=None):
    """-> ('rom', off) | ('ram', key, size, name) | ('hw', addr, name) | None; an address of the
    program that runs from RAM carries the other reading (game RAM) as a last element.
    ram_first: True / False to force the RAM / program reading of such an address."""
    lab = prog.label_by_name.get(text)
    if lab is not None:
        return ("rom", lab.off)
    for r in prog.ram_syms:
        if r.name == text:
            return ("ram", r.addr, r.size, r.name)
    if text in hardware.BY_NAME:
        return ("hw", hardware.BY_NAME[text], text)
    m = analysis.AUTO_RE.match(text)
    if m:
        text = m.group(2)
    try:
        s = text.lstrip("$")
        if ":" not in s and len(s) <= 4:
            a = int(s, 16)
        else:
            a = parse_addr(s)
    except ValueError:
        return None
    if a < 0x10000:
        if M.iram_off(a) is None and (a in hardware.REGS or 0x2100 <= a < 0x4400):
            return ("hw", a, hardware.REGS.get(a))
        if a < 0x2000:
            return ("ram", 0x7E0000 | a, 1, None)
        if prog.ram_key(a) is None:
            return None
    off = to_off(a)
    if off is not None and off < prog.n and prog.region_of(off) is not None and (a >> 16) not in (0x7E, 0x7F):
        return ("rom", off)
    if off is not None and off >= M.size and prog.kind[off]:
        key = prog.ram_key(a)
        if key is not None and ram_first is not False:
            # a program runs there at one time and the game uses the same RAM at another
            syms = [r for r in prog.ram_syms if r.addr <= key < r.addr + max(r.size, 1)]
            if ram_first or syms:
                exact = [r for r in syms if r.addr == key]
                return ("ram", key, 1, exact[0].name if exact else None, ("program", off))
        return ("rom", off, ("ram", key)) if key is not None else ("rom", off)
    key = prog.ram_key(a)
    if key is not None:
        hit = prog.ram_lookup(key, None)
        return ("ram", key, 1, hit[0].name if hit and hit[1] == 0 else None)
    return None


def list_module(prog, module, unnamed_only):
    rows = []
    for r in prog.routines:
        reg = prog.region_of(r)
        if reg.module != module:
            continue
        lab = prog.labels[r]
        if unnamed_only and not lab.auto:
            continue
        end = prog.routine_end(r)
        callers = len(set(prog.routine_of(s) for (s, k, w) in xrefs_rom(prog, r)))
        ins = prog.insn.get(r)
        rows.append((r, end - r, callers, ins.tier if ins else 0, lab.name))
    if unnamed_only:
        rows.sort(key=lambda t: (-t[2], t[0]))
    print("; module %s: %d routine(s)%s" % (module, len(rows), " without a name" if unnamed_only else ""))
    print("; address   bytes  callers tier  name")
    for (r, size, callers, tier, name) in rows:
        print("%s  %6d  %6d  %3d   %s" % (fa(canon(r)), size, callers, tier, name))


def list_values(prog, module):
    """Numbers in the calls of a module that have a constant group with constants, but no constant."""
    has = {c.group for c in prog.db.consts.values()}
    calls = [c for c in prog.service_calls.values() if prog.region_of(c.off).module == module]
    rows = [(k, cs) for k, cs in services.unnamed_values(prog, calls).items() if k[0] in has]
    if rows:
        print("; %d value(s) in service calls without a constant (python tools/show.py <group>=<value>):" % len(rows))
    for (group, value, fmt), cs in sorted(rows, key=lambda r: (r[0][0], -len(r[1]), r[0][1])):
        print("%-16s %-8s %4d  %s" % (group, services.number(value, fmt), len(cs), ", ".join(fa(canon(c.off)) for c in cs[:4]) + (" ..." if len(cs) > 4 else "")))


def list_modules(prog):
    mods = {}
    for reg in prog.regions:
        m = mods.setdefault(reg.module, {"ranges": [], "files": 0, "code": 0, "heur": 0, "routines": 0, "named": 0})
        m["ranges"].append((reg.start, reg.end))
        m["files"] += 1
    for off in prog.insn_offs:
        ins = prog.insn[off]
        m = mods[prog.region_of(off).module]
        m["code"] += ins.ln
        if ins.tier > 1:
            m["heur"] += ins.ln
    for r in prog.routines:
        m = mods[prog.region_of(r).module]
        m["routines"] += 1
        if not prog.labels[r].auto:
            m["named"] += 1
    print("%-14s %5s %8s %8s %8s %6s  %s" % ("module", "files", "code", "heur.", "routines", "named", "ranges"))
    for name, m in mods.items():
        rg = []
        for (s, e) in m["ranges"]:
            if rg and rg[-1][1] == s:
                rg[-1][1] = e
            else:
                rg.append([s, e])
        print("%-14s %5d %8d %8d %8d %6d  %s" % (name, m["files"], m["code"], m["heur"], m["routines"], m["named"],
                                                 " ".join("%s-%s" % (fa(s), fa(e)) for s, e in rg)))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("target", nargs="?")
    ap.add_argument("size", nargs="?", help="+N: the range of N bytes from the target on")
    ap.add_argument("-n", type=int, default=400, help="maximum lines of listing (default 400)")
    ap.add_argument("--at", action="store_true")
    ap.add_argument("--refs", action="store_true")
    ap.add_argument("--list", metavar="MODULE")
    ap.add_argument("--unnamed", metavar="MODULE")
    ap.add_argument("--modules", action="store_true")
    ap.add_argument("--dp", metavar="HEX")
    ap.add_argument("--module", metavar="MODULE")
    ap.add_argument("--frame", metavar="ROUTINE")
    ap.add_argument("--frames", metavar="MODULE")
    ap.add_argument("--ram", action="store_true", help="the RAM references, not the program that runs at this address")
    ap.add_argument("--program", "--boot", action="store_true", help="the program that runs at this address, not the RAM references")
    args = ap.parse_args(argv)
    database, prog, g = load()
    if args.frame or args.frames:
        from snesdis.model import frames
        return frames.show(prog, args.frame, args.frames, resolve)
    if args.modules:
        list_modules(prog)
        return 0
    if args.list or args.unnamed:
        list_module(prog, args.list or args.unnamed, bool(args.unnamed))
        if args.unnamed:
            list_values(prog, args.unnamed)
        return 0
    if args.dp:
        v = int(args.dp.lstrip("$"), 16)
        n = 0
        for off in prog.insn_offs:
            ins = prog.insn[off]
            if OPS[ins.op][1] in analysis.DP_MODES and ins.val == v:
                reg = prog.region_of(off)
                if args.module and reg.module != args.module:
                    continue
                n += 1
                if n <= args.n:
                    print("%s  %-24s in %s" % (fa(canon(off)), g.insn_text(ins), routine_label(prog, off)))
        print("; %d instruction(s) with direct-page operand $%02X" % (n, v))
        return 0
    if not args.target:
        ap.print_help()
        return 1
    span = resolve_range(prog, args.target, args.size)
    if span is not None:
        show_range(prog, g, *span, args.n)
        return 0
    if args.size is not None:
        print("no range of the ROM: %s %s (want C0:1234 +$CC, or C0:1234-C0:1300)" % (args.target, args.size))
        return 1
    r = resolve(prog, args.target, True if args.ram else (False if args.program else None))
    s = resolve_service(prog, args.target) if r is None or ":" in args.target else None
    if s is not None:
        show_service(prog, g, s[1], args.n) if s[0] == "service" else show_value(prog, g, *s[1:], args.n)
        return 0
    if r is None:
        print("cannot resolve %r (want an address like C0:012C or $1D01, or a name)" % args.target)
        return 1
    if r[0] == "rom":
        if args.refs:
            off = prog.anchor(r[1])[0]
            lab = prog.labels.get(off)
            print("; %s%s" % (fa(canon(off)), "  " + lab.name if lab else ""))
            print_xrefs(prog, off, args.n)
        else:
            show_routine(prog, g, r[1], args.n, args.at)
    elif r[0] == "ram":
        show_ram(prog, g, r[1], r[2], r[3], False, args.n)
    else:
        show_ram(prog, g, r[1], 1, r[2], True, args.n)
    if r[0] in ("rom", "ram") and isinstance(r[-1], tuple):
        v = next(v for v in overlays.of(prog) if v.vo <= (r[1] if r[0] == "rom" else r[-1][1]) < v.off_end)
        name = "the %s program" % (v.image or "RAM")
        other = "the RAM references" if r[-1][0] == "ram" else "the listing of " + name
        print("; %s is both code/data of %s and game RAM (%s-%04X); for %s: python tools/show.py %s %s" % (
            args.target, name, fa(v.ram), v.end - 1 & 0xFFFF, other, args.target,
            "--ram" if r[-1][0] == "ram" else "--program"))
    return 0


