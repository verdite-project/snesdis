"""Stack-frame layouts for the naming of frame locals (frames.txt, docs/database.md "Frame locals").

    layout(prog, routine off)   -> Layout: prologue, frame value, every direct-page operand under
                                   D=frame in the routine with what the byte is
    module_summary(prog, mod)   -> [(routine off, name, frame values, operands, named, unnamed offsets)]

Used by `tools/show.py --frame <routine>` and `--frames <module>`.

Byte positions are counted from the stack pointer at routine entry: position 0 is the free byte S
pointed at when the routine was entered, positions 1..2 (1..3 after JSL) are the return address,
higher positions belong to the caller (arguments it pushed before the call, its own frame), and
positions 0, -1, -2, ... are what the routine pushed (saved registers in push order, then the
locals the SBC reserved). Under `D=frame-$NN` the direct-page operand $oo is position $oo - $NN.
"""
import bisect
import collections

from snesdis.c816 import OPS, fa, canon
from snesdis.model import analysis

XREG = {"LDX", "STX", "CPX", "LDY", "STY", "CPY"}
READS = {"LDA", "LDX", "LDY", "ADC", "SBC", "CMP", "CPX", "CPY", "AND", "ORA", "EOR", "BIT", "PEI"}
WRITES = {"STA", "STX", "STY", "STZ"}
PUSH_WHAT = {"PHD": "saved D", "PHP": "saved P", "PHA": "pushed A", "PHX": "pushed X", "PHY": "pushed Y",
             "PHB": "saved DB", "PHK": "pushed K", "PEA": "pushed constant", "PEI": "pushed word", "PER": "pushed address"}


class Layout:
    pass


def access(ins):
    """(first byte, bytes, kind) the operand touches in the direct page: kind 'r', 'w', 'rw' or 'ptr'."""
    mn, mode = OPS[ins.op]
    if mode in ("di", "diy", "dxi"):
        return ins.val, 2, "ptr"
    if mode in ("dil", "dily"):
        return ins.val, 3, "ptr"
    w = 1 if (ins.x if mn in XREG else ins.m) else 2
    if mn == "PEI":
        w = 2
    kind = "r" if mn in READS else "w" if mn in WRITES else "rw"
    return ins.val, w, kind


def prologue(prog, start, stop):
    """Pushes from routine entry to `stop` (the first instruction that runs on the frame):
    ([(low position, size, what)], text of the prologue, S at the TCD) -- positions from entry."""
    s = 0
    pushes = []
    words = []
    a_from_s = None
    o = start
    while o in prog.insn:
        ins = prog.insn[o]
        mn = OPS[ins.op][0]
        if o >= stop and mn not in ("TCS", "TSC", "SEC", "CLC", "SBC", "ADC", "REP", "SEP", "INC", "DEC") and \
                mn not in PUSH_WHAT and mn not in ("PLA", "PLX", "PLY", "PLB", "PLP", "PLD"):
            break                              # after the TCD: the TCS that reserves locals, pushes and pulls
        words.append(mn.lower() + ("" if OPS[ins.op][1] in ("imp", "acc") else " #$%X" % ins.val
                                   if OPS[ins.op][1] in ("im", "ix", "i8") else " $%X" % ins.val))
        if mn in PUSH_WHAT:
            n = {"PHD": 2, "PHP": 1, "PHB": 1, "PHK": 1, "PEA": 2, "PEI": 2, "PER": 2,
                 "PHA": 1 if ins.m else 2, "PHX": 1 if ins.x else 2, "PHY": 1 if ins.x else 2}[mn]
            pushes.append((s - n + 1, n, PUSH_WHAT[mn]))
            s -= n
        elif mn in ("PLA", "PLX", "PLY", "PLB", "PLP", "PLD"):
            n = {"PLD": 2, "PLB": 1, "PLP": 1, "PLA": 1 if ins.m else 2}.get(mn, 1 if ins.x else 2)
            s += n
            while pushes and pushes[-1][0] <= s:
                pushes.pop()
        elif mn == "TSC":
            a_from_s = s
        elif mn == "SBC" and OPS[ins.op][1] == "im" and a_from_s is not None:
            a_from_s -= ins.val
        elif mn == "ADC" and OPS[ins.op][1] == "im" and a_from_s is not None:
            a_from_s += ins.val
        elif mn in ("INC", "DEC") and OPS[ins.op][1] == "acc" and a_from_s is not None:
            a_from_s += 1 if mn == "INC" else -1
        elif mn == "TCS" and a_from_s is not None:
            if a_from_s < s:
                pushes.append((a_from_s + 1, s - a_from_s, "locals (reserved by the SBC)"))
            s = a_from_s
        elif mn in ("JSR", "JSL", "RTS", "RTL", "JMP", "JML", "BRA", "BRL") or OPS[ins.op][1] == "r":
            break
        o += ins.ln
    return pushes, "; ".join(words), s


def return_size(prog, start):
    """2 (called with JSR), 3 (JSL), None (no static caller or both)."""
    kinds = set()
    for (site, _k) in prog.refs.get(start, ()):
        ins = prog.insn.get(site)
        if ins is not None and ins.op in (0x20, 0xFC):
            kinds.add(2)
        elif ins is not None and ins.op == 0x22:
            kinds.add(3)
    return kinds.pop() if len(kinds) == 1 else None


def what_at(pos, pushes, ret):
    if pos >= 1:
        if ret is not None and pos <= ret:
            return "return address"
        if ret is None and pos <= 2:
            return "return address (JSR; +1 more byte after JSL)"
        return "caller's stack: argument (pos %+d)" % pos
    for (lo, n, what) in pushes:
        if lo <= pos < lo + n:
            return what
    return "below the frame (free stack)" if pos < min([lo for (lo, _n, _w) in pushes] + [1]) else "?"


def layout(prog, start):
    end = prog.routine_end(start)
    offs = prog.insn_offs
    dctx = prog.ctx["D"]
    lo, hi = bisect.bisect_left(offs, start), bisect.bisect_left(offs, end)
    L = Layout()
    L.start, L.end = start, end
    L.ks = collections.Counter()
    L.uses = collections.defaultdict(list)        # dp offset -> [(insn off, kind, width, k or None)]
    L.inherited = collections.Counter()           # frame values of operands that run on the caller's frame
    # the routine's own frame starts after the TCD of its straight-line prologue; operands under D=frame
    # before it (or in a routine with no TCD) run on the frame of the routine that called it
    first = None
    o = start
    while o in prog.insn and o < end:
        ins = prog.insn[o]
        mn = OPS[ins.op][0]
        if mn == "TCD":
            first = o + ins.ln
            break
        if OPS[ins.op][1] in ("r", "rl") or mn in ("JSR", "JSL", "JMP", "JML", "RTS", "RTL", "RTI"):
            break
        o += ins.ln
    for i in range(lo, hi):
        o = offs[i]
        d = dctx.get(o)
        if d is None or d[0] != "frame":
            continue
        ins = prog.insn[o]
        if OPS[ins.op][1] not in analysis.DP_MODES:
            continue
        b, w, kind = access(ins)
        if first is None or o < first:
            L.inherited[d[1]] += 1
            L.uses[b].append((o, kind, w, None))
            continue
        L.ks[d[1]] += 1
        L.uses[b].append((o, kind, w, d[1]))
    L.first = first
    L.pushes, L.prologue, L.s_at = prologue(prog, start, first) if first is not None else ([], "", 0)
    L.ret = return_size(prog, start)
    return L


def describe(prog, L, out):
    """Text lines of a layout."""
    lab = prog.labels.get(L.start)
    out.append("; frame of %s  %s-%s" % (lab.name if lab else "?", fa(canon(L.start)), fa(canon(L.end - 1) + 1)))
    if L.first is None:
        out.append(";   no TCD in the prologue: no frame of its own")
    else:
        out.append(";   prologue: %s" % L.prologue)
        out.append(";   frame: %s; return address %s" % (
            ", ".join("D=frame%+d (%d operands)" % (k, n) for k, n in sorted(L.ks.items())) or "no operands",
            "%d bytes" % L.ret if L.ret else "size unknown (no single kind of static caller)"))
    if L.inherited:
        out.append(";   on the caller's frame (D not set here): %s; positions are the caller's" % ", ".join(
            "D=frame%+d of the caller's entry (%d operands)" % (k, n) for k, n in sorted(L.inherited.items())))
    for (lo, n, what) in sorted(L.pushes, reverse=True):
        out.append(";   positions %+d..%+d  %s" % (lo, lo + n - 1, what))
    if L.uses:
        out.append(";   %-5s %-5s %-24s %-5s %-24s %s" % ("dp", "pos", "name", "uses", "accesses", "what"))
    for b in sorted(L.uses):
        lst = L.uses[b]
        k = lst[0][3]
        names = []
        for (o, *_x) in lst:
            f = prog.frame_ref.get(o)
            t = ("@%s" % f[0].name + ("+%d" % f[1] if f[1] else "")) if f else "-"
            if t not in names:
                names.append(t)
        acc = collections.Counter("%s%d" % (kind, 8 * w) for (_o, kind, w, _k) in lst)
        out.append(";   $%02X   %-5s %-24s %-5d %-24s %s" % (
            b, "%+d" % (b + k) if k is not None else "call", ",".join(names), len(lst),
            " ".join("%s:%d" % (a, n) for a, n in sorted(acc.items())),
            what_at(b + k, L.pushes, L.ret) if k is not None else "caller's frame (offset of the caller's D)"))
        out.append(";         at " + " ".join(fa(canon(o)) for (o, _kd, _w, _k) in lst[:12]) + (" ..." if len(lst) > 12 else ""))


def module_summary(prog, module):
    """[(routine off, name, {k: n}, operands, named, [unnamed dp offsets])] for routines of a module with
    direct-page operands under D=frame."""
    res = []
    for r in prog.routines:
        reg = prog.region_of(r)
        if reg is None or reg.module != module:
            continue
        L = layout(prog, r)
        nops = sum(len(v) for v in L.uses.values())
        if not nops:
            continue
        named = sum(1 for v in L.uses.values() for (o, *_x) in v if o in prog.frame_ref)
        left = sorted(b for b, v in L.uses.items() if any(o not in prog.frame_ref for (o, *_x) in v))
        lab = prog.labels.get(r)
        ks = dict(L.ks)
        for k, n in L.inherited.items():
            ks["caller%+d" % k] = n
        res.append((r, lab.name if lab else fa(canon(r)), ks, nops, named, left))
    return res


def counts(prog):
    """{module: (frame operands named, total)} over every direct-page operand under D=frame."""
    c = collections.defaultdict(lambda: [0, 0])
    for o, d in prog.ctx["D"].items():
        if d[0] != "frame" or o not in prog.insn or OPS[prog.insn[o].op][1] not in analysis.DP_MODES:
            continue
        reg = prog.region_of(o)
        if reg is None:
            continue
        c[reg.module][1] += 1
        if o in prog.frame_ref:
            c[reg.module][0] += 1
    return c


def stack_counts(prog):
    """{module: (stack-relative operands named, total)} over every `$nn,s` / `($nn,s),y` operand."""
    c = collections.defaultdict(lambda: [0, 0])
    for o in prog.insn_offs:
        if OPS[prog.insn[o].op][1] not in ("sr", "sry"):
            continue
        reg = prog.region_of(o)
        if reg is None:
            continue
        c[reg.module][1] += 1
        if o in prog.frame_ref:
            c[reg.module][0] += 1
    return c


def describe_stack(prog, start, end, out):
    """Text lines for the stack-relative operands of a routine: S at the instruction (from the entry),
    the operand, the position of the cell, what it is, its name."""
    offs = prog.insn_offs
    lo, hi = bisect.bisect_left(offs, start), bisect.bisect_left(offs, end)
    rows = []
    for i in range(lo, hi):
        o = offs[i]
        ins = prog.insn[o]
        if OPS[ins.op][1] not in ("sr", "sry"):
            continue
        rows.append(o)
    if not rows:
        return
    pushes = stack_pushes(prog, start, end)
    ret = return_size(prog, start)
    out.append(";   stack-relative operands (positions from S at entry; s+N / s-N in frames.txt):")
    out.append(";   %-8s %-6s %-7s %-6s %-24s %s" % ("at", "S", "operand", "pos", "name", "what"))
    for o in rows:
        ins = prog.insn[o]
        k = prog.sdepth.get(o)
        f = prog.frame_ref.get(o)
        name = ("@%s" % f[0].name + ("+%d" % f[1] if f[1] else "")) if f else "-"
        if k is None:
            out.append(";   %-8s %-6s $%02X,s   %-6s %-24s %s" % (fa(canon(o)), "?", ins.val, "?", name, "S unknown here"))
            continue
        pos = k + ins.val
        what = what_at(pos, pushes.get(o, []), ret)
        out.append(";   %-8s %-6s $%02X,s   %-6s %-24s %s" % (fa(canon(o)), "%+d" % k, ins.val, "s%+d" % pos, name, what))


def stack_pushes(prog, start, end):
    """{insn off: [(low position, size, what)]} -- the bytes pushed since entry that are still on the
    stack at each instruction, along the straight line of the routine (pulls drop them; a branch target
    keeps the list of the line before it). A rough guide for show.py, not used by the generator."""
    res = {}
    pushes = []
    s = 0
    o = start
    while o in prog.insn and o < end:
        ins = prog.insn[o]
        mn = OPS[ins.op][0]
        k = prog.sdepth.get(o)
        if k is not None and k != s:          # resynchronise with the tracked depth
            s = k
            while pushes and pushes[-1][0] <= s:
                pushes.pop()
        res[o] = list(pushes)
        if mn in PUSH_WHAT:
            n = {"PHD": 2, "PHP": 1, "PHB": 1, "PHK": 1, "PEA": 2, "PEI": 2, "PER": 2,
                 "PHA": 1 if ins.m else 2, "PHX": 1 if ins.x else 2, "PHY": 1 if ins.x else 2}[mn]
            pushes.append((s - n + 1, n, PUSH_WHAT[mn] + " (at %s)" % fa(canon(o))))
            s -= n
        elif mn in ("PLA", "PLX", "PLY", "PLB", "PLP", "PLD"):
            n = {"PLD": 2, "PLB": 1, "PLP": 1, "PLA": 1 if ins.m else 2}.get(mn, 1 if ins.x else 2)
            s += n
            while pushes and pushes[-1][0] <= s:
                pushes.pop()
        o += ins.ln
    return res


def show(prog, routine, module, resolve):
    """show.py --frame ROUTINE / --frames MODULE."""
    if routine:
        r = resolve(prog, routine)
        if r is None or r[0] != "rom":
            print("cannot resolve %r to code" % routine)
            return 1
        start = prog.routine_of(r[1])
        out = []
        L = layout(prog, start)
        describe(prog, L, out)
        describe_stack(prog, L.start, L.end, out)
        print("\n".join(out))
        return 0
    rows = module_summary(prog, module)
    tn = tt = 0
    for (r, name, ks, nops, named, left) in rows:
        tn += named
        tt += nops
        print("%s  %-36s %-16s %4d/%-4d %s" % (fa(canon(r)), name, ",".join(("frame%+d" % k) if isinstance(k, int) else k for k in sorted(ks, key=str)),
                                            named, nops, " ".join("$%02X" % b for b in left)))
    print("; %d routine(s), frame operands named %d of %d" % (len(rows), tn, tt))
    return 0
