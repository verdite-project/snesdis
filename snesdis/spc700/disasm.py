"""SPC700 disassembler core: instruction decoding and a recursive-descent tracer.

    python tools/spc700/disasm.py IMAGE ORG [ENTRY ...]      quick traced listing (hex addresses)

The listing printed here is an exploration aid.  Source files are produced by
tools/spc700/gensrc.py, which adds names, comments and data layout from a map file and
writes text that tools/spc700/asm.py assembles back to the same bytes.
"""

from snesdis import cli
from snesdis.spc700.opcodes import OPCODES, SWAPPED, placeholders, length, RET_OPS, STOP_OPS, JMP_ABS, JMP_IND_X, BRA, CALL


class Insn:
    """One decoded instruction.  operands: list of (kind, value) in text order."""
    __slots__ = ("pc", "op", "size", "mnem", "tmpl", "operands", "p")

    def __init__(self, pc, op, size, mnem, tmpl, operands):
        self.pc, self.op, self.size, self.mnem, self.tmpl, self.operands = pc, op, size, mnem, tmpl, operands
        self.p = 0          # direct-page flag in effect when the instruction runs (set by trace)

    def branch_target(self):
        for k, v in self.operands:
            if k == "r":
                return v
        return None

    def render(self, fmt):
        """fmt(kind, value, insn) -> text for one operand."""
        out = []
        it = iter(self.operands)
        t = self.tmpl
        i = 0
        while i < len(t):
            if t[i] == "%":
                k, v = next(it)
                out.append(fmt(k, v, self))
                i += 2
            else:
                out.append(t[i])
                i += 1
        s = "".join(out)
        return self.mnem + (" " + s if s else "")


def decode(mem, org, pc):
    """Decode the instruction at address pc of image mem loaded at org."""
    o = pc - org
    op = mem[o]
    mnem, tmpl = OPCODES[op]
    size = length(op)
    if o + size > len(mem):
        return None
    kinds = placeholders(tmpl)
    order = list(range(len(kinds)))
    if op in SWAPPED:
        order.reverse()
    vals = [None] * len(kinds)
    p = o + 1
    for idx in order:                      # byte order -> text position
        k = kinds[idx]
        if k in ("d", "i", "u"):
            vals[idx] = mem[p]
            p += 1
        elif k == "r":
            d = mem[p]
            p += 1
            vals[idx] = None               # fixed up below (needs the end address)
            rel = d - 256 if d >= 128 else d
        elif k in ("a", "m"):
            vals[idx] = mem[p] | (mem[p + 1] << 8)
            p += 2
    for idx, k in enumerate(kinds):
        if k == "r":
            vals[idx] = (pc + size + rel) & 0xFFFF
    return Insn(pc, op, size, mnem, tmpl, list(zip(kinds, vals)))


def trace(mem, org, entries, tables=(), stops=()):
    """Recursive descent from the entry points.

    tables: iterable of (address, count) word tables whose entries are code addresses.
    stops:  addresses where tracing must not continue (known data).
    The direct-page flag P is followed through SETP/CLRP so that direct-page operands can
    be shown in the right page; subroutines and table entries are assumed to start with P
    clear, and a branch that reaches an instruction with the other P state is an error.
    Returns (code: dict pc -> Insn, targets: dict address -> set of 'j'/'c'/'t' kinds)."""
    end = org + len(mem)
    code = {}
    targets = {}
    work = [(e, 0) for e in entries]
    for t, n in tables:
        for i in range(n):
            o = t - org + 2 * i
            a = mem[o] | (mem[o + 1] << 8)
            targets.setdefault(a, set()).add("t")
            work.append((a, 0))
    stops = set(stops)
    covered = set()
    while work:
        pc, p = work.pop()
        if pc in code and code[pc].p != p and code[pc].op not in (0x20, 0x40):
            raise ValueError("P flag conflict at %04X" % pc)
        while org <= pc < end and pc not in code and pc not in stops:
            if pc in covered:
                raise ValueError("instruction overlap at %04X" % pc)
            ins = decode(mem, org, pc)
            if ins is None:
                break
            ins.p = p
            code[pc] = ins
            if ins.op == 0x40:
                p = 1
            elif ins.op == 0x20:
                p = 0
            covered.update(range(pc + 1, pc + ins.size))
            op = ins.op
            bt = ins.branch_target()
            if bt is not None:
                targets.setdefault(bt, set()).add("j")
                work.append((bt, p))
            if op == CALL:
                a = ins.operands[0][1]
                targets.setdefault(a, set()).add("c")
                work.append((a, 0))
            if op == JMP_ABS:
                a = ins.operands[0][1]
                targets.setdefault(a, set()).add("j")
                work.append((a, p))
                break
            if op in RET_OPS or op in STOP_OPS or op == JMP_IND_X or op == BRA:
                break
            pc += ins.size
            if pc in code and code[pc].p != p and code[pc].op not in (0x20, 0x40):
                raise ValueError("P flag conflict at %04X" % pc)
    return code, targets


def _plain(k, v, ins):
    if k == "d" and ins.p:
        return "$1%02X" % v
    if k in ("d", "i", "u"):
        return "$%02X" % v
    if k in ("a", "r"):
        return "$%04X" % v
    if k == "m":
        return "$%04X.%d" % (v & 0x1FFF, v >> 13)
    raise ValueError(k)


def listing(mem, org, entries, tables=(), stops=()):
    code, targets = trace(mem, org, entries, tables, stops)
    end = org + len(mem)
    pc = org
    out = []
    while pc < end:
        if pc in code:
            ins = code[pc]
            mark = ""
            if pc in targets:
                mark = "".join(sorted(targets[pc]))
            raw = mem[pc - org:pc - org + ins.size].hex(" ")
            out.append("%-2s %04X  %-9s %s" % (mark, pc, raw, ins.render(_plain)))
            if ins.op in RET_OPS or ins.op in (JMP_ABS, JMP_IND_X, BRA) or ins.op in STOP_OPS:
                out.append("")
            pc += ins.size
        else:
            q = pc
            while q < end and q not in code and q - pc < 16 and (q == pc or q not in targets):
                q += 1
            mark = "".join(sorted(targets.get(pc, ""))) if pc in targets else ""
            out.append("%-2s %04X  .byte %s" % (mark, pc, ", ".join("$%02X" % b for b in mem[pc - org:q - org])))
            pc = q
    return "\n".join(out)


def main(argv=None):
    ap = cli.parser(__doc__)
    ap.add_argument("image", metavar="IMAGE")
    ap.add_argument("org", metavar="ORG", help="load address, hex")
    ap.add_argument("entries", nargs="*", metavar="ENTRY", help="entry point, or TABLE:COUNT: a table of code addresses")
    args = ap.parse_args(argv)
    data = open(args.image, "rb").read()
    org = int(args.org, 16)
    ents, tabs = [], []
    for a in args.entries:
        if ":" in a:                       # TABLE:COUNT  word table of code addresses
            t, n = a.split(":")
            tabs.append((int(t, 16), int(n)))
        else:
            ents.append(int(a, 16))
    print(listing(data, org, ents or [org], tabs))
