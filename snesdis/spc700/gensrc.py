"""Generate SPC700 assembly source from a binary image and a map file.

    python tools/spc700/gensrc.py IMAGE MAP OUTDIR

The map file is the record of what has been learnt about the image: where the code and
the data are, and the names and comments.  The output is a set of .s files that
tools/spc700/asm.py assembles back to exactly IMAGE (gensrc checks this itself).

Map file: one statement per line, '#' starts a comment line.  Addresses are hex.

    org   ADDR                    load address of the image
    top   FILE                    name of the top-level file (includes the others)
    file  ADDR FILE [title...]    start a new source file at ADDR
    inc   FILE                    an existing hand-written include, added to the top file
    entry ADDR                    code entry point for the tracer
    stop  ADDR                    never trace into this address
    label ADDR NAME               global label (code or data)
    local ADDR NAME               cheap local label "@NAME"
    var   ADDR NAME [SIZE [COMMENT]]   RAM variable (not in the image), written to
                                  ram.inc in the order given; a name with SIZE > 1 also
                                  covers NAME+1 ...
    ext   ADDR NAME [SIZE]        like var, but defined in a hand-written include (inc)
    rcmt  TEXT                    comment line in ram.inc at this point (empty = blank)
    const NAME VALUE              named constant (VALUE is copied verbatim)
    imm   ADDR TEXT               text of the immediate operand of the instruction at ADDR
    opnd  ADDR N TEXT             text of operand N (0-based) of the instruction at ADDR; the address in
                                  the operand then gets no label of its own
    bytes ADDR COUNT [NAME [PER_LINE]]    data bytes
    words ADDR COUNT [NAME [PER_LINE]]    data words (shown as labels when they hit a global one)
    nums  ADDR COUNT [NAME [PER_LINE]]    data words that are numbers, whatever address they equal
    ptrs  ADDR COUNT [NAME [PER_LINE]]    words that are code addresses (traced)
    bit   ADDR N NAME             show bit N of the variable at ADDR as NAME (a const)
    row   ADDR TEXT               replacement text for the data row that starts at ADDR
                                  (symbolic values; the round-trip check still applies)
    cmt   ADDR TEXT               comment line placed before ADDR (repeatable; empty TEXT
                                  gives an empty comment line)
    eol   ADDR TEXT               end-of-line comment for the line at ADDR

Labels that are not named get automatic names: sub_XXXX for call targets and table
entries, loc_XXXX / @loc_XXXX for branch targets, data_XXXX for data.  A cheap local is
used only when every reference is inside the same global-label scope.  An operand that
names a byte inside an instruction (code that changes itself) is shown as the label of
that instruction + N.
"""
import os
import re
import sys

from snesdis import cli
from snesdis.spc700 import asm
from snesdis.spc700.disasm import trace
from snesdis.spc700.opcodes import OPCODES, RET_OPS, STOP_OPS, JMP_ABS, JMP_IND_X, BRA, placeholders


class MapError(Exception):
    pass


class Map:
    def __init__(self, path):
        self.org = None
        self.top = "main.s"
        self.files = []        # (addr, name, title)
        self.incs = []
        self.entries = []
        self.stops = []
        self.labels = {}       # addr -> name (global)
        self.locals = {}       # addr -> name (without @)
        self.vars = []         # (addr, name, size, comment); addr None = comment line
        self.exts = []         # same, but defined in a hand-written include
        self.consts = []       # (name, value text)
        self.opnd = {}         # (addr, n) -> text ; n = 'i' for immediates
        self.data = []         # (addr, kind, count, name, perline)
        self.cmt = {}
        self.eol = {}
        self.rows = {}         # data row address -> replacement directive text
        self.bits = {}         # (variable address, bit) -> constant name
        with open(path, "r", encoding="utf-8") as f:
            for no, raw in enumerate(f, 1):
                line = raw.rstrip("\n")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                try:
                    self._line(line)
                except (ValueError, IndexError) as e:
                    raise MapError("%s:%d: %s (%s)" % (path, no, line.strip(), e)) from None

    def _line(self, line):
        parts = line.split()
        kind = parts[0]

        def rest(n):
            return line.split(None, n)[n] if len(parts) > n else ""
        if kind == "org":
            self.org = int(parts[1], 16)
        elif kind == "top":
            self.top = parts[1]
        elif kind == "inc":
            self.incs.append(parts[1])
        elif kind == "file":
            self.files.append((int(parts[1], 16), parts[2], rest(3)))
        elif kind == "entry":
            self.entries.append(int(parts[1], 16))
        elif kind == "stop":
            self.stops.append(int(parts[1], 16))
        elif kind == "label":
            a = int(parts[1], 16)
            if a in self.labels or a in self.locals:
                raise ValueError("address labelled twice")
            self.labels[a] = parts[2]
        elif kind == "local":
            a = int(parts[1], 16)
            if a in self.labels or a in self.locals:
                raise ValueError("address labelled twice")
            self.locals[a] = parts[2].lstrip("@")
        elif kind in ("var", "ext"):
            size = int(parts[3]) if len(parts) > 3 else 1
            (self.vars if kind == "var" else self.exts).append((int(parts[1], 16), parts[2], size, rest(4)))
        elif kind == "rcmt":
            self.vars.append((None, None, 0, rest(1)))
        elif kind == "const":
            self.consts.append((parts[1], rest(2)))
        elif kind == "imm":
            self.opnd[(int(parts[1], 16), "i")] = rest(2)
        elif kind == "opnd":
            self.opnd[(int(parts[1], 16), int(parts[2]))] = rest(3)
        elif kind in ("bytes", "words", "nums", "ptrs"):
            a = int(parts[1], 16)
            name = parts[3] if len(parts) > 3 and parts[3] != "-" else None
            per = int(parts[4]) if len(parts) > 4 else (16 if kind == "bytes" else 8)
            self.data.append((a, kind, int(parts[2]), name, per))
            if name:
                if a in self.labels or a in self.locals:
                    raise ValueError("address labelled twice")
                self.labels[a] = name
        elif kind == "bit":
            self.bits[(int(parts[1], 16), int(parts[2]))] = parts[3]
        elif kind == "row":
            self.rows[int(parts[1], 16)] = rest(2)
        elif kind == "cmt":
            self.cmt.setdefault(int(parts[1], 16), []).append(rest(2))
        elif kind == "eol":
            self.eol[int(parts[1], 16)] = rest(2)
        else:
            raise ValueError("unknown statement")


def has_dp_twin():
    """Opcodes with an absolute operand whose mnemonic also has the same shape in direct page."""
    shapes = {}
    for op, (m, t) in enumerate(OPCODES):
        shapes.setdefault((m, t.replace("%a", "%d")), []).append(op)
    out = set()
    for op, (m, t) in enumerate(OPCODES):
        if "%a" in t and len(shapes[(m, t.replace("%a", "%d"))]) > 1:
            out.add(op)
    return out


DP_TWIN = has_dp_twin()


def generate(image, mp):
    org = mp.org
    end = org + len(image)
    tables = [(a, n) for a, k, n, _nm, _p in mp.data if k == "ptrs"]
    data_at = {}
    for a, k, n, nm, per in mp.data:
        size = n * (1 if k == "bytes" else 2)
        for i in range(a, a + size):
            if i in data_at:
                raise MapError("data regions overlap at %04X" % i)
            data_at[i] = (a, k, n, per)
    code, targets = trace(image, org, mp.entries or [org], tables, list(mp.stops) + list(data_at))
    for pc, ins in code.items():
        for i in range(pc, pc + ins.size):
            if i in data_at:
                raise MapError("code at %04X overlaps a data region" % pc)

    # ---- variables
    var_at = {}
    for a, name, size, _c in mp.vars + mp.exts:
        if a is None:
            continue
        for i in range(size):
            if a + i in var_at:
                raise MapError("variable %s overlaps %s" % (name, var_at[a + i][0]))
            var_at[a + i] = (name, i)

    def var_text(addr):
        if addr in var_at:
            n, off = var_at[addr]
            return n if off == 0 else "%s+%d" % (n, off)
        return None

    # ---- labels: explicit, then automatic
    labels = dict(mp.labels)         # global
    locs = dict(mp.locals)           # cheap local
    for a in list(labels) + list(locs):
        if not org <= a < end:
            raise MapError("label %04X outside the image" % a)
    inside = {i: pc for pc, ins in code.items() for i in range(pc + 1, pc + ins.size)}
    for a, name in list(labels.items()) + list(locs.items()):
        if a in inside:
            raise MapError("label %s at %04X is inside the instruction at %04X: give that one a name, and an operand that names "
                           "this byte is shown as NAME+%d" % (name, a, inside[a], a - inside[a]))

    # data words that point into the image are references too
    word_refs = {}
    for a, k, n, _nm, _p in mp.data:
        if k in ("words", "ptrs"):
            for i in range(n):
                v = image[a - org + 2 * i] | (image[a - org + 2 * i + 1] << 8)
                if k == "ptrs" or v in labels:
                    word_refs.setdefault(v, []).append(a + 2 * i)

    refs = {}                        # target -> list of referencing addresses
    for pc, ins in code.items():
        for n, (k, v) in enumerate(ins.operands):
            if (pc, n) in mp.opnd:           # the text of the map stands there: only automatic names in it count
                for t in re.findall(r"(?:sub|loc|data)_([0-9A-F]{4})\b", mp.opnd[(pc, n)]):
                    refs.setdefault(int(t, 16), []).append(pc)
                continue
            if k == "r" or (k == "a" and ins.op in (0x3F, 0x5F)):
                refs.setdefault(v, []).append(pc)
            elif k == "a" and org <= v < end:
                refs.setdefault(v, []).append(pc)
            elif k == "m" and org <= (v & 0x1FFF) < end:
                refs.setdefault(v & 0x1FFF, []).append(pc)
    for v, lst in word_refs.items():
        refs.setdefault(v, []).extend(lst)
    for v in [v for v in refs if v in inside]:            # shown as the start of the instruction + N
        refs.setdefault(inside[v], []).extend(refs.pop(v))

    auto_local = {}
    for t in sorted(refs):
        if t in labels or t in locs:
            continue
        if not org <= t < end:
            continue
        kinds = targets.get(t, set())
        if t in code:
            if "c" in kinds or "t" in kinds:
                labels[t] = "sub_%04X" % t
            else:
                auto_local[t] = "loc_%04X" % t
        elif t in data_at:
            a = data_at[t][0]                 # referenced inside a table: label its start
            if a not in labels and a not in locs:
                labels[a] = "data_%04X" % a
        else:
            labels[t] = "data_%04X" % t
    # undeclared data gets a label at its start
    pc = org
    while pc < end:
        if pc in code:
            pc += code[pc].size
            continue
        if pc not in data_at and pc not in labels and pc not in locs:
            labels[pc] = "data_%04X" % pc
            print("gensrc: warning: undeclared bytes at %04X" % pc)
        while pc < end and pc not in code:
            pc += 1

    # promote automatic locals that are referenced from another scope
    def scope_of(addr, starts):
        lo, hi = 0, len(starts)
        while lo < hi:
            mid = (lo + hi) // 2
            if starts[mid] <= addr:
                lo = mid + 1
            else:
                hi = mid
        return starts[lo - 1] if lo else None

    while True:
        starts = sorted(labels)
        changed = False
        for t in sorted(auto_local):
            st = scope_of(t, starts)
            if any(scope_of(r, starts) != st for r in refs.get(t, [])):
                labels[t] = auto_local.pop(t)
                changed = True
                break
        if not changed:
            break
    starts = sorted(labels)
    for t, name in locs.items():
        st = scope_of(t, starts)
        for r in refs.get(t, []):
            if scope_of(r, starts) != st:
                raise MapError("local @%s at %04X is referenced from %04X in another scope "
                               "(label %s is in between)" % (name, t, r, labels[max(st or 0, scope_of(r, starts) or 0)]))
    for t, name in auto_local.items():
        locs[t] = name

    def label_text(addr):
        if addr in labels:
            return labels[addr]
        if addr in locs:
            return "@" + locs[addr]
        if addr in inside:
            return "%s+%d" % (label_text(inside[addr]), addr - inside[addr])
        if addr in data_at:                   # inside a table: nearest label before it
            a = addr
            while a >= data_at[addr][0]:
                if a in labels:
                    return "%s+%d" % (labels[a], addr - a)
                a -= 1
        return None

    # ---- operand text
    def operand(k, v, ins, n):
        if (ins.pc, n) in mp.opnd:
            return mp.opnd[(ins.pc, n)]
        if k == "i" and (ins.pc, "i") in mp.opnd:
            return mp.opnd[(ins.pc, "i")]
        if k == "d":
            addr = v | (0x100 if ins.p else 0)
            t = var_text(addr)
            if ins.p:
                if t is None:
                    return "<$%04X" % addr
                return "<" + t if "+" not in t else "<(%s)" % t
            return t if t is not None else "$%02X" % v
        if k in ("i", "u"):
            return "$%02X" % v
        if k == "r":
            return label_text(v)
        if k == "a":
            t = label_text(v) if org <= v < end else var_text(v)
            if t is None:
                t = "$%04X" % v
            if v < 0x100 and ins.op in DP_TWIN:
                t = "a:" + t
            return t
        if k == "m":
            addr, bit = v & 0x1FFF, v >> 13
            t = label_text(addr) if org <= addr < end else var_text(addr)
            if t is None:
                t = "$%04X" % addr
            return "%s.%d" % (t, bit)
        raise ValueError(k)

    def render(ins):
        out, n, i, t = [], 0, 0, ins.tmpl
        while i < len(t):
            if t[i] == "%":
                k, v = ins.operands[n]
                text = operand(k, v, ins, n)
                if k == "m" and (v & 0x1FFF, v >> 13) in mp.bits:
                    text = text[:text.rindex(".") + 1] + mp.bits[(v & 0x1FFF, v >> 13)]
                out.append(text)
                n += 1
                i += 2
                if k == "d" and t[i:i + 1] == "." and t[i + 1:i + 2].isdigit():
                    key = (v | (0x100 if ins.p else 0), int(t[i + 1]))
                    if key in mp.bits:          # var.3 -> var.BIT_NAME
                        out.append("." + mp.bits[key])
                        i += 2
            else:
                out.append(t[i])
                i += 1
        s = "".join(out)
        return ins.mnem + (" " + s if s else "")

    # ---- emit
    files = sorted(mp.files) or [(org, "code.s", "")]
    if files[0][0] != org:
        raise MapError("the first file must start at the org address")
    outputs = {}
    cur = None

    def put(s=""):
        cur.append(s)

    def comments(addr):
        for c in mp.cmt.get(addr, []):
            put(("; " + c).rstrip())

    def lab_lines(addr):
        if addr in labels:
            put(labels[addr] + ":")
        elif addr in locs:
            put("@" + locs[addr] + ":")

    line_addrs = set()

    def line(body, addr):
        line_addrs.add(addr)
        s = "        " + body
        if addr in mp.eol:
            s = "%-39s ; %s" % (s, mp.eol[addr])
        put(s)

    fidx = 0
    pc = org
    flow_break = False
    while pc < end:
        if fidx < len(files) and files[fidx][0] == pc:
            cur = outputs.setdefault(files[fidx][1], [])
            if files[fidx][2]:
                put("; " + files[fidx][2])
                put()
            fidx += 1
            flow_break = False
        elif fidx < len(files) and files[fidx][0] < pc:
            raise MapError("file boundary %04X is inside an instruction or data row" % files[fidx][0])
        if pc in code:
            ins = code[pc]
            if (pc in labels or pc in mp.cmt or flow_break) and cur and cur[-1] != "":
                put()
            comments(pc)
            lab_lines(pc)
            line(render(ins), pc)
            flow_break = ins.op in RET_OPS or ins.op in STOP_OPS or ins.op in (JMP_ABS, JMP_IND_X, BRA)
            pc += ins.size
            continue
        # data
        if pc in data_at:
            a, k, n, per = data_at[pc]
            if a != pc:
                raise MapError("data row misaligned at %04X" % pc)
            unit = 1 if k == "bytes" else 2
            stop = a + n * unit
        else:
            k, per, unit = "bytes", 16, 1
            stop = pc
            while stop < end and stop not in code and stop not in data_at:
                stop += 1
        if cur and cur[-1] != "":
            put()
        first = True
        while pc < stop:
            if not first and (pc in labels or pc in mp.cmt) and cur[-1] != "":
                put()
            comments(pc)
            lab_lines(pc)
            row = []
            q = pc
            while q < stop and len(row) < per and (q == pc or (q not in labels and q not in locs
                                                               and q not in mp.cmt and q not in mp.eol)):
                if unit == 1:
                    row.append("$%02X" % image[q - org])
                else:
                    v = image[q - org] | (image[q - org + 1] << 8)
                    t = label_text(v) if (k == "ptrs" or k == "words" and v in labels) and org <= v < end else None
                    row.append(t or "$%04X" % v)
                q += unit
            if pc in mp.rows:
                line(mp.rows[pc], pc)
            else:
                line((".byte " if unit == 1 else ".word ") + ", ".join(row), pc)
            pc = q
            first = False
        flow_break = True

    # labels and annotations that did not land on a line are mistakes in the map
    for a, name in sorted(list(labels.items()) + list(locs.items())):
        if a not in line_addrs:
            raise MapError("label %s at %04X is inside a data word" % (name, a))
    for what, addrs in (("eol", mp.eol), ("cmt", mp.cmt), ("row", mp.rows),
                        ("imm/opnd", {a for a, _n in mp.opnd})):
        for a in sorted(addrs):
            if a not in line_addrs:
                raise MapError("%s %04X: no instruction or data row starts there" % (what, a))
    for (a, n), text in mp.opnd.items():
        if a in code and n == "i" and all(k != "i" for k, _v in code[a].operands):
            raise MapError("imm %04X: the instruction has no immediate operand" % a)
    return outputs, labels, locs, var_at, []


def write(image, mp, outdir, header=None):
    outputs, labels, locs, var_at, _ = generate(image, mp)
    os.makedirs(outdir, exist_ok=True)
    names = [f[1] for f in sorted(mp.files)] or ["code.s"]
    # RAM / constants include
    ram = ["; RAM variables and constants of the sound driver.",
           "; Generated by tools/spc700/gensrc.py from the driver map; see docs/formats/sound.md.", ""]
    if mp.consts:
        w = max(len(n) for n, _ in mp.consts)
        for n, v in mp.consts:
            if n == "-":
                ram.append(("; " + v).rstrip() if v else "")
            else:
                ram.append("%-*s = %s" % (w, n, v))
        ram.append("")
    if mp.vars:
        w = max(len(n) for a, n, _s, _c in mp.vars if a is not None)
        for a, n, s, c in mp.vars:
            if a is None:
                ram.append(("; " + c).rstrip() if c else "")
                continue
            ln = "%-*s = $%0*X" % (w, n, 2 if a < 0x100 else 4, a)
            if c:
                ln = "%-32s; %s" % (ln, c)
            ram.append(ln)
    with open(os.path.join(outdir, "ram.inc"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(ram).rstrip() + "\n")
    for name, lines in outputs.items():
        while lines and lines[-1] == "":
            lines.pop()
        with open(os.path.join(outdir, name), "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
    top = list(header or [])
    for inc in mp.incs:
        top.append('.include "%s"' % inc)
    top.append('.include "ram.inc"')
    top.append("")
    top.append(".org $%04X" % mp.org)
    top.append("")
    for n in names:
        top.append('.include "%s"' % n)
    with open(os.path.join(outdir, mp.top), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(top) + "\n")
    # self-check
    out, org, _syms, _lst = asm.assemble(os.path.join(outdir, mp.top))
    if out != image:
        n = next((i for i, (x, y) in enumerate(zip(out, image)) if x != y), min(len(out), len(image)))
        raise MapError("generated source does not assemble back: first difference at $%04X "
                       "(%d bytes built, %d expected)" % (mp.org + n, len(out), len(image)))
    return labels, locs


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("image", metavar="IMAGE")
    ap.add_argument("map", metavar="MAP")
    ap.add_argument("outdir", metavar="OUTDIR")
    args = ap.parse_args(argv)
    image = open(args.image, "rb").read()
    try:
        mp = Map(args.map)
        labels, locs = write(image, mp, args.outdir)
    except (MapError, asm.AsmError) as e:
        sys.exit("gensrc: " + str(e))
    auto = [n for n in list(labels.values()) + list(locs.values())
            if n.startswith(("sub_", "loc_", "data_"))]
    print("gensrc: %d global labels, %d locals, %d automatic names; round trip OK (%d bytes)" % (
        len(labels), len(locs), len(auto), len(image)))
