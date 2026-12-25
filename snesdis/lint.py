#!/usr/bin/env python3
"""Check the database (db/) for problems.

    python tools/lint.py                  everything
    python tools/lint.py --module NAME    only problems in db/modules/NAME/
    python tools/lint.py --errors         errors only (no style warnings)

Reports: lines that cannot be parsed; duplicate or conflicting names; overlapping ranges;
entries that point at addresses that do not exist or are not what the entry needs (a
comment that is not on an instruction, a label inside an instruction, an operand override
that does not evaluate to the bytes in the ROM); entries filed under the wrong module;
name-style violations (CLAUDE.md, "Naming style").

An entry with an error is left out of the build: the generator ignores it and writes the raw
form, and tools/build.py ends with BUILD NOT OK. Exit status is 1 when there are errors, 0 otherwise.
"""
import argparse
import os
import re
import sys

from snesdis.codec import registry as codecreg
from snesdis import profile as gameprofile

from snesdis import c816
from snesdis.c816 import fa, canon, to_off
from snesdis.mapping import M
from snesdis import db as dbmod
from snesdis.db import Problem, ROOT
from snesdis.trace import run as tracemod
from snesdis.model import analysis, cpu, services
from snesdis.source import gen

ROUTINE_RE = re.compile(r"^[A-Z][A-Za-z0-9]*(_[A-Za-z0-9]+)+$")
DATA_RE = re.compile(r"^[A-Z][A-Za-z0-9]*(_[A-Za-z0-9]+)*$")
LOCAL_RE = re.compile(r"^[a-z][A-Za-z0-9_]*$")
CAMEL_RE = re.compile(r"^[a-z][A-Za-z0-9]*$")
PASCAL_RE = re.compile(r"^[A-Z][A-Za-z0-9]*$")
CONST_RE = re.compile(r"^[A-Z][A-Z0-9]*(_[A-Z0-9]+)*$")


def style_checks(database, prog, out):
    def warn(obj, msg):
        out.append(Problem("warning", obj.file, obj.line, msg))

    for a, lb in database.labels.items():
        if lb.name is None:
            continue
        if analysis.AUTO_RE.match(lb.name):
            continue                    # reported by the generator
        if gameprofile.addr_in_name(lb.name):
            warn(lb, "label %s: no address in a name once the thing is understood" % lb.name)
        if lb.kind in ("routine", "entry") and not ROUTINE_RE.match(lb.name):
            warn(lb, "routine name %s: want Subsystem_VerbNoun" % lb.name)
        elif lb.kind in ("data", "table") and not DATA_RE.match(lb.name):
            warn(lb, "data label %s: want PascalCase, optionally Subsystem_Name" % lb.name)
        elif lb.kind == "local" and not LOCAL_RE.match(lb.name):
            warn(lb, "local label %s: want a lower-case name (written without the @)" % lb.name)
    for r in database.ram:
        if not CAMEL_RE.match(r.name) and not analysis.AUTO_RE.match(r.name):
            warn(r, "RAM name %s: want lowerCamelCase" % r.name)
        elif gameprofile.addr_in_name(r.name) and not analysis.AUTO_RE.match(r.name):
            warn(r, "RAM name %s: no address in a name once the thing is understood" % r.name)
    for st in database.structs.values():
        if not PASCAL_RE.match(st.name):
            warn(st, "struct name %s: want PascalCase" % st.name)
        fields = sorted(st.all_fields())
        seen = set()
        for (o, z, name) in fields:
            if not CAMEL_RE.match(name):
                warn(st, "field %s::%s: want lowerCamelCase" % (st.name, name))
            if name in seen:
                out.append(Problem("error", st.file, st.line, "struct %s: field %s defined twice" % (st.name, name)))
            seen.add(name)
            if o + z > st.size:
                out.append(Problem("error", st.file, st.line, "struct %s: field %s ends past size $%X" % (st.name, name, st.size)))
    for c in database.consts.values():
        if not CONST_RE.match(c.name):
            warn(c, "constant %s: want UPPER_SNAKE" % c.name)
    for fs in database.forms.values():
        if not CONST_RE.match(fs[0].name):
            warn(fs[0], "service %s: want UPPER_SNAKE" % fs[0].name)


def misfiled(database, out):
    """Entries whose address belongs to another module than the directory they are in."""
    def check(addr, obj_file, obj_line, what, mod):
        if mod is None:
            return
        home = database.module_at(addr)
        if home is not None and home != mod:
            out.append(Problem("warning", obj_file, obj_line,
                               "%s at %s belongs to module %s (move the line to db/modules/%s/)" % (what, fa(addr), home, home)))

    for a, lb in database.labels.items():
        check(a, lb.file, lb.line, "label", lb.module)
    for d in database.data:
        check(d.start, d.file, d.line, "data definition", d.module)
    for c in database.contexts:
        check(c.start, c.file, c.line, "context", c.module)
    for a, (text, file, line) in database.operands.items():
        mod = os.path.basename(os.path.dirname(file))
        check(a, file, line, "operand override", mod)


def ram_overlaps(prog, out):
    """Names of one scope that share bytes. An operand gets the innermost name, so a name inside a larger one takes
    its bytes from it, and what lies between such names is still called after the larger one."""
    for scope, lst in prog.ram_by_scope.items():
        prev = None
        inside = {}                                 # the larger symbol -> names inside it
        for (s, e, sym) in lst:
            part = (sym.args or {}).get("part")
            if prev is not None and s < prev[1] and e > prev[1]:
                out.append(Problem("warning", sym.file, sym.line, "RAM %s (%s, %d bytes) partly overlaps %s" % (
                    sym.name, fa(s), e - s, prev[2].name)))
            elif prev is not None and s < prev[1]:
                if not part:
                    inside.setdefault(prev, []).append(sym)
            elif part:
                out.append(Problem("warning", sym.file, sym.line, "RAM %s (%s) is marked `part`, and no larger name is "
                                   "around it" % (sym.name, fa(s))))
            if prev is None or e > prev[1]:
                prev = (s, e, sym)
        for (s, e, big), syms in inside.items():
            out.append(Problem("warning", big.file, big.line, "RAM %s (%s, %d bytes) covers %s%s: is it that long? If so, give each "
                               "name inside it the word `part`, or a scope" % (big.name, fa(s), e - s, ", ".join("%s (%s)" % (
                                   x.name, fa(x.addr)) for x in syms[:4]), " and %d more" % (len(syms) - 4) if len(syms) > 4 else "")))


def context_checks(database, prog, g, out):
    """Misuse of the context forms that the generator cannot reject itself: a view list (X=A|B,
    X=Struct:view, X=ptr, X=offset) that changes no operand in its range, and a scope name that no
    RAM symbol uses (usually a typo)."""
    scopes = set()
    for sc in prog.ram_by_scope:
        if sc is not None:
            scopes.add(sc)
    for c in database.contexts:
        if c.auto:
            continue
        for key in ("X", "Y", "D"):
            raw = c.regs.get(key, "")
            if ("|" in raw or ":" in raw or raw in ("ptr", "offset")) and id(c) not in g.ctx_used:
                out.append(Problem("warning", c.file, c.line, "context %s=%s changes no operand in %s-%s "
                                   "(narrower ranges may override it)" % (key, raw, fa(c.start), fa(c.end))))
                break
        raw = c.regs.get("scope")
        if raw and raw not in ("?", "none", "unknown"):
            for name in raw.lstrip("+").split(","):
                if name and name not in scopes:
                    out.append(Problem("warning", c.file, c.line, "context scope=%s: no RAM symbol has scope=%s" % (
                        raw, name)))


def processor_checks(prog, out):
    """Code that the SA-1 alone runs, with an operand for work RAM or registers that it does not see."""
    per = {}
    for o, a in cpu.strange(prog) if M.mode == "sa1" else ():
        per.setdefault(prog.routine_of(o), []).append((o, a))
    for lst in per.values():
        o, a = lst[0]
        out.append(Problem("warning", None, 0, "%s: only the SA-1 runs this code, and it has nothing at %s%s: cpu.txt or a seed is wrong, or D or DB (snesdis.py cpu --why)" % (
            fa(canon(o)), fa(a), ", and %d more" % (len(lst) - 1) if len(lst) > 1 else "")))


def codec_labels_fresh(database, out):
    """db/assets/labels/<codec>/labels.txt must be what the codecs' label writer writes now: a codec
    change (or a new module label at one of their addresses) must not leave them stale."""
    reg = codecreg.current()
    files, probs = reg.label_files(database)
    for c, text in files.items():
        path = os.path.join(database.dir, "assets", "labels", c, "labels.txt")
        try:
            with open(path, encoding="utf-8") as f:
                old = f.read()
        except OSError:
            old = None
        if old != text:
            out.append(Problem("error", path, 0, "out of date: run %s" % reg.labels_command))
    for msg in probs:
        out.append(Problem("warning", None, 0, "codec label left out of db/assets/labels: %s" % msg))


def align_checks(database, prog, g, out):
    """`align <range> <n>` lines: the start must be where the generator starts an item (an
    instruction, a label, a typed, table or codec range), so that padding can go in front of it, and
    the range must lie in one source file."""
    for (s, e, n, f, l) in database.aligns:
        o = to_off(s)
        if o is None or o >= prog.n:
            out.append(Problem("error", f, l, "align %s-%s: not a ROM address" % (fa(s), fa(e))))
            continue
        reg = prog.region_of(o)
        if reg is None or o + (e - s) > reg.offend:
            out.append(Problem("error", f, l, "align %s-%s: the range must lie inside one source file" % (fa(s), fa(e))))
        elif o not in g.item_starts:
            out.append(Problem("error", f, l, "align %s-%s: no item starts at %s (want an instruction, a label, "
                               "or the start of a typed, table or codec range)" % (fa(s), fa(e), fa(s))))
        elif getattr(reg, "fixed", False):
            out.append(Problem("warning", f, l, "align %s-%s: the file is `fixed` and never moves" % (fa(s), fa(e))))


def half_banks(prog, g, out):
    """Data in the upper half of a bank that is reached through a mirror which shows only that half ($00-$3F, $80-$BF),
    in a file that a moved or modified build may put into the lower half: one warning for each file and mirror."""
    from snesdis.build import shiftcheck
    room = {r.off: a for a in g.areas for r in a[5]}
    found = {}
    for f in shiftcheck.symbolic_fields(prog, g)[0]:
        t = f.target
        if t is None or t >= M.size or prog.kind[t] or M.whole_bank(f.addr >> 16) or to_off(f.addr) != t:
            continue
        reg = prog.region_of(t)
        if room[reg.off][1] & 0xFFFF < 0x8000 and not getattr(reg, "fixed", False):
            found.setdefault((reg.off, f.addr >> 16), []).append((t, f.site))
    for (off, bank), sites in sorted(found.items()):
        reg = prog.region_of(off)
        t, site = min(sites)
        half = reg.start & 0xFF0000 | 0x8000
        cut = "cut the file at %s and give the upper part run=%02X" % (fa(half), bank) if reg.start < half else "give it run=%02X" % bank
        out.append(Problem("warning", os.path.join(prog.db.dir, "modules.txt"), reg.line, "%s has no run=, and %d address(es) reach its data "
                           "through bank $%02X, which shows only the upper half (first: %s, from %s): a moved build may put it into the lower half; %s" % (
                               reg.path, len(sites), bank, fa(canon(t)), fa(canon(site)), cut)))


def code_overlaps(database, out):
    prev = None
    for c in database.code:
        if prev is not None and c.start < prev.end:
            out.append(Problem("error", None, 0, "code ranges %s-%s and %s-%s overlap (re-run tools/dis/trace.py)" % (
                fa(prev.start), fa(prev.end), fa(c.start), fa(c.end))))
        prev = c


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--module")
    ap.add_argument("--errors", action="store_true")
    args = ap.parse_args(argv)
    database = dbmod.DB()
    img = tracemod.load_image(database)
    prog = analysis.Program(img, database)
    g = gen.Generator(prog, None)
    g.generate()
    extra = []
    for msg in g.unused():
        extra.append(Problem("warning", None, 0, msg))
    style = []
    if not args.errors:
        style_checks(database, prog, style)
        misfiled(database, style)
        ram_overlaps(prog, style)
        context_checks(database, prog, g, style)
    code_overlaps(database, extra)
    align_checks(database, prog, g, extra)
    processor_checks(prog, extra)
    half_banks(prog, g, extra)
    codec_labels_fresh(database, extra)
    extra += [Problem(*x) for x in services.lint(prog)]
    from snesdis import unrefcheck
    unref_notes = unrefcheck.check(prog, extra, Problem)
    problems = database.problems + prog.problems + extra + style
    if args.module:
        # <NAME>_DB may give the database with forward slashes: compare normalised absolute paths
        norm = lambda f: os.path.normcase(os.path.abspath(f))
        want = os.path.join(norm(database.dir), "modules", os.path.normcase(args.module)) + os.sep
        also = set(norm(x[0]) for x in database.extra.get(args.module, ()))
        problems = [p for p in problems if p.file and (norm(p.file).startswith(want) or norm(p.file) in also)]
    if args.errors:
        problems = [p for p in problems if p.sev == "error"]
    seen = set()
    nerr = nwarn = 0
    for sev in ("error", "warning"):
        for p in problems:
            if p.sev != sev:
                continue
            text = str(p)
            if text in seen:
                continue
            seen.add(text)
            print(text)
            if sev == "error":
                nerr += 1
            else:
                nwarn += 1
    for (f, n, msg) in unref_notes:
        if not args.module:
            print("%s:%d: note: %s" % (os.path.relpath(f, ROOT).replace("\\", "/") if f else "?", n, msg))
    from snesdis.model import frames
    fc = frames.counts(prog)
    mods = [args.module] if args.module else sorted(fc)
    print("frames: frame operands named %d of %d%s" % (
        sum(fc[m][0] for m in mods if m in fc), sum(fc[m][1] for m in mods if m in fc),
        "" if args.module else " (" + ", ".join("%s %d/%d" % (m, fc[m][0], fc[m][1]) for m in mods) + ")"))
    sc = frames.stack_counts(prog)
    smods = [args.module] if args.module else sorted(sc)
    print("frames: stack-relative operands named %d of %d%s" % (
        sum(sc[m][0] for m in smods if m in sc), sum(sc[m][1] for m in smods if m in sc),
        "" if args.module else " (" + ", ".join("%s %d/%d" % (m, sc[m][0], sc[m][1]) for m in smods) + ")"))
    named = sum(1 for l in prog.labels.values() if not l.auto)
    print("lint: %d error(s), %d warning(s); %d labels named of %d; %d RAM symbols, %d structs, %d constants" % (
        nerr, nwarn, named, len(prog.labels), len(prog.ram_syms), len(database.structs), len(database.consts)))
    return 1 if nerr else 0
