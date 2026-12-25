"""Static checks for relocatable source.

1. verify(prog, g, built, ...): is a shifted build the original with every address moved, and nothing
   else? The layout map of the generator (g.pieces: original bytes -> new run address) says where
   every original byte must be. The verdict is OK only when all of this holds:

   accounting   every original byte is placed in the ROM or belongs to a filler run the layout leaves
                out; no two pieces share a byte; every byte of the new ROM no piece covers is filler.
   bytes        a byte that differs from the original lies in a symbolic field (below). There is no
                exception for codec ranges, only for a range with a verifier of its own.
   fields       the value of EVERY symbolic field is checked, changed or not, and of every operand
                whose target the CPU's own rules give, symbolic or not. The expected value is computed
                from the ORIGINAL BYTES and the layout map, never from the expression the generator
                wrote: the original value is resolved to the original byte it addresses, that byte is
                looked up in the map, and the emitted field must encode the address found there.
   program that runs from RAM the packed bytes are unpacked (toolkit/snesdis/build/overlays.py); the result must be the linked
                image byte for byte, and that image is held to the rules `bytes` and `fields`.
   labels       every label in the linker's label file is at the address the map gives it.

   What the field's own bytes do not say comes from the database and is counted as such: the bank of a
   16-bit immediate or pointer word (BANK_SOURCE), and the label a biased base belongs to.

2. raw_scan(prog, g): operands and data words that are still numbers but whose value, in its
   context, looks like a ROM address -- the relocations that are still missing. Classes:

     ctl        JMP/JSR/JSL/JML/BRL with a numeric operand
     long-rom   long operand into ROM written as a number
     abs-rom?   absolute data operand >= $8000 (or any, with DB a ROM bank) whose data bank is unknown
     abs-noctx  absolute data operand $2000-$7FFF, $4400-$7FFF with an unknown data bank
     neg-index  `lda $FFC8,x` in a bank with RAM below $2000: taken as X - $38, not as an address
     imm-code   16-bit immediate equal to the address of a routine start / code label in the bank
                the code runs in (LDA/LDX/LDY/PEA/CPX..)
     imm-data   16-bit immediate equal to a data label (start of a typed range, codec range or
                referenced data) in the bank the code runs in or in the bank of a nearby bank immediate
     imm-bank   8-bit immediate that is a ROM bank ($C0-$DF for 2 MB HiROM, or $40-$5F) pushed/stored next to a pointer
     mvn-rom    MVN/MVP whose source bank is a ROM bank (the source address is in X)
     data-ptr   a word in untyped (incbin) data outside codec ranges that equals a routine start in
                the same bank (address-like; may be coincidence)

3. coverage(dirs): which symbolic fields changed value in which shifted build, from the
   shift-fields.tsv files the builds write, and which never changed in any.

    python tools/dis/shiftcheck.py selftest                    synthetic cases, no ROM needed
    python tools/dis/shiftcheck.py coverage DIR... [--list FILE]
"""
import bisect
import collections
import itertools
import os

from snesdis import cli
from snesdis import expr as exprmod
from snesdis import profile as gameprofile
from snesdis.build.overlays import contents
from snesdis.c816 import OPS, canon, fa, to_off
from snesdis.mapping import M
from snesdis.model import packed, views
from snesdis.model.analysis import DP_MODES, ABS_MODES, LONG_MODES, AUTO_TOKEN_RE


_out = None                     # the mapping of the build that is checked, when it is a larger ROM than the original


def file_off(addr):
    """Run address in ROM -> file offset."""
    return (_out or M).rom_off(addr)


# ---------------------------------------------------------------------------------- fields
# kind -> (what it is, where the bank of the target comes from)
KINDS = collections.OrderedDict((
    ("branch8", ("8-bit relative branch", "program bank")),
    ("branch16", ("BRL / PER", "program bank")),
    ("jump16", ("JSR / JMP absolute", "program bank")),
    ("jumptab", ("JMP / JSR (table,X) operand", "program bank")),
    ("jump24", ("JSL / JML", "in the field")),
    ("long", ("24-bit data operand", "in the field")),
    ("abs", ("16-bit data operand, data bank known", "register context")),
    ("abs-label", ("16-bit data operand, data bank unknown", "database")),
    ("imm16", ("16-bit immediate, address", "database")),
    ("imm16-1", ("16-bit immediate / PEA, return address (routine - 1)", "database")),
    ("imm-lo", ("immediate, low byte of an address", "database")),
    ("imm-hi", ("immediate, high byte of an address", "database")),
    ("imm-bank", ("immediate, bank byte", "in the field")),
    ("imm-upper", ("16-bit immediate, high and bank byte of an address", "database")),
    ("mvn-bank", ("MVN / MVP source bank", "in the field")),
    ("bank-base", ("24-bit operand at the start of a label's bank", "in the field")),
    ("jumptable", ("jump table entry", "database")),
    ("jumptable-1", ("entry of a table of return addresses (routine - 1)", "database")),
    ("ptr16", ("16-bit entry of a typed pointer table", "database")),
    ("ptr24", ("24-bit entry of a typed pointer table", "in the field")),
    ("codec16", ("16-bit pointer field in codec or untyped data", "database")),
    ("codec24", ("24-bit pointer field in codec or untyped data", "in the field")),
    ("packed24", ("24-bit pointer field with lin=, base= or flags=", "database")),
    ("call-bank", ("bank byte of an address among the parameters of a service", "in the field")),
    ("edited", ("pointer in a changed codec range (--mod)", "codec")),
    ("number", ("operand left as a number with a ROM target by the CPU's rules", "register context")),
))
BANK_KINDS = frozenset(("imm-bank", "mvn-bank", "bank-base"))
CONST = "constant"          # RAM, hardware register, record offset, constant: never changes


class Field:
    """One value in the original image: `n` bytes at image offset `off` that encode
    part(address of `target` + bias), or for a packed pointer (model/packed.py) its value in the form `part`: (packed.Form, the original value, whose flags stay). `addr` is the full address the original value names (with the
    mirror bank it is written with); `anchor` the label the database names in an operand override; `jump` the instruction
    that goes to the target in its own program bank."""
    __slots__ = ("site", "off", "n", "kind", "target", "addr", "part", "bias", "anchor", "jump")

    def __init__(self, site, off, n, kind, target, addr, part, bias=0, anchor=None, jump=None):
        self.jump = site if kind in ("jump16", "jumptab") else jump
        self.site, self.off, self.n, self.kind = site, off, n, kind
        self.target, self.addr, self.part, self.bias, self.anchor = target, addr, part, bias, anchor


PARTS = {
    "addr": lambda a: a,
    "bank": lambda a: (a >> 16) & 0xFF,
    "bank<<8": lambda a: (a >> 8) & 0xFF00,
    "lo": lambda a: a & 0xFF,
    "hi": lambda a: (a >> 8) & 0xFF,
    "bank<<16": lambda a: a & 0xFF0000,
    "upper": lambda a: (a >> 8) & 0xFFFF,
}


def _declared_label(prog, off):
    """The ROM/overlay label a database operand override names -> (offsets, all other symbols are
    plain constants?, text). Only the name is used, never the arithmetic around it."""
    text = prog.db.operands[canon(off)][0]

    def retarget(m):
        o = to_off(int(m.group(2), 16)) if m.group(1) != "ram" else None
        lab = prog.labels.get(o) if o is not None else None
        return lab.text if lab is not None else m.group(0)

    labels, consts = set(), True
    for part in AUTO_TOKEN_RE.sub(retarget, text).split(","):
        for (k, v) in exprmod.tokenize(part):
            if k != "sym":
                continue
            if v.startswith("@"):
                o = prog.cheap_names.get((prog.scope_of(off), v[1:]))
                if o is not None:
                    labels.add(o)
            elif v in prog.label_by_name:
                labels.add(prog.label_by_name[v].off)
            elif prog.db.consts.get(v) is None:
                consts = False
    return sorted(labels), consts, text


def cpu_target(prog, ins):
    """(address, kind) an operand names by the CPU's own rules (program bank, operand bytes, the data
    bank of the register context), or None."""
    mode = OPS[ins.op][1]
    pc = prog.value(ins.off)
    if mode in ("r", "rl"):
        w = 8 * (ins.ln - 1)
        v = ins.val - (1 << w) if ins.val >> (w - 1) else ins.val
        return (pc & 0xFF0000) | ((pc + ins.ln + v) & 0xFFFF), "branch8" if mode == "r" else "branch16"
    if ins.op in (0x20, 0x4C):
        return (pc & 0xFF0000) | ins.val, "jump16"
    if ins.op in (0x22, 0x5C):
        return ins.val, "jump24"
    if ins.op == 0xF4:
        return None
    if mode == "axi":
        return (pc & 0xFF0000) | ins.val, "jumptab"
    if mode in LONG_MODES:
        return ins.val, "long"
    if mode in ABS_MODES or mode in ("ai", "ail"):
        a, _assumed = prog.mem_address(ins)
        return (a, "abs") if a is not None else None
    return None


def _operand_fields(prog, ins, out, problems, pinned):
    """Fields of one symbolic instruction."""
    off, n, v = ins.off, ins.ln - 1, ins.val
    mode = OPS[ins.op][1]
    at = off + 1

    def add(kind, target, addr, part, bias=0, anchor=None, n_=n, at_=at):
        out.append(Field(off, at_, n_, kind, target, addr, part, bias, anchor))

    def const(at_=at, n_=n):
        out.append(Field(off, at_, n_, CONST, None, 0, "addr"))

    label = None
    if canon(off) in prog.db.operands:
        labs, consts, text = _declared_label(prog, off)
        if len(labs) > 1:
            problems.append((off, "operand names several labels, cannot be checked: %s" % text))
            return
        if not labs:
            c = cpu_target(prog, ins)
            t = to_off(c[0]) if c is not None else None
            # (a store into the ROM does nothing, so its address may be a number that means no place)
            if consts and t is not None and t < prog.n and (c[1] in ("jump16", "jump24") or OPS[ins.op][0][:2] == "ST"):
                pinned.append((off, "%s = %s: pinned to its address by a constant of the database" % (
                    text, fa(c[0]))))
            elif t is not None and t < M.size and mode not in ("ax", "ay"):
                add(c[1], t, c[0], "rel" if mode in ("r", "rl") else "addr")
                return
            const()
            return
        label = labs[0]
    if mode == "bm":
        if label is None:
            const()
            return
        const(at, 1)                                    # the destination bank (RAM)
        a = (v >> 8) << 16 | (prog.value(label) & 0xFFFF)    # the bank as it is written, which may be a mirror
        if to_off(a) != label:
            problems.append((off, "bank of the block move and bank of its label do not name the same ROM bytes"))
            return
        add("mvn-bank", label, a, "bank", n_=1, at_=at + 1)
        return
    if mode in ("im", "ix") or ins.op == 0xF4:
        if label is None and off in prog.immptr:
            label = prog.immptr[off]
        if label is None:
            const()
            return
        a = prog.value(label)
        if n == 2 and v not in (a & 0xFFFF, a - 1 & 0xFFFF) and views.word("", a, v) or views.MARK in ent_text(prog, off):
            a = views.low_view(a)
        view = v << 16 | a & 0xFFFF
        if v < 0x100 and v != a >> 16 and to_off(view) == label and "^" in ent_text(prog, off):
            a = view                                    # the bank byte of another view of the label ($06 for $86)
        cands = [k for k, p in (("imm-bank", "bank"), ("imm-lo", "lo"), ("imm-hi", "hi")) if PARTS[p](a) == v]
        if n == 1 and len(cands) > 1:
            # two parts of the address are the same byte: only here the database's operator decides
            t = prog.db.operands[canon(off)][0]
            want = "imm-lo" if ("<" in t or ".lobyte" in t) else "imm-hi" if (">" in t or ".hibyte" in t) else "imm-bank"
            cands = [k for k in cands if k == want]
        if n == 1:
            if not cands:
                problems.append((off, "8-bit immediate is no part of the address of its label"))
                return
            add(cands[0], label, a, {"imm-bank": "bank", "imm-lo": "lo", "imm-hi": "hi"}[cands[0]])
        elif v == (a >> 8) & 0xFFFF and ">> 8" in ent_text(prog, off):
            add("imm-upper", label, a, "upper")
        elif v == a & 0xFFFF and "^" not in ent_text(prog, off):
            # at 80:8000 the address is also bank << 8: the database's operator decides
            add("imm16", label, a, "addr", anchor=label)
        elif v == a >> 16:
            add("imm-bank", label, a, "bank")
        elif v == (a >> 8) & 0xFF00:
            add("imm-bank", label, a, "bank<<8")
        elif v == (a - 1) & 0xFFFF:
            add("imm16-1", label, a, "addr", -1)
        else:
            full = (a & 0xFF0000) | v
            add("imm16", to_off(full), full, "addr", anchor=label)
        return
    c = cpu_target(prog, ins)
    if label is None:
        if c is None or ins.tgt is None:
            const()                                     # RAM, register, record field: no ROM address
            return
        add(c[1], to_off(c[0]), c[0], "rel" if mode in ("r", "rl") else "addr")
        return
    if mode in LONG_MODES and ins.op not in (0x22, 0x5C) and (v & 0xFFFF) < 0x10 and (
            to_off(v) is None or to_off(v) < label or "<< 16" in prog.db.operands[canon(off)][0]
            or "$FF0000" in prog.db.operands[canon(off)][0]):
        # the index register holds the address inside the bank: only the bank of the label counts
        # (written with any mirror of that bank, so the label's address is taken through the operand's)
        a = (v & 0xFF0000) | (prog.value(label) & 0xFFFF)
        if to_off(a) != label:
            problems.append((off, "bank of the operand and bank of its label do not name the same ROM bytes"))
            return
        add("bank-base", label, a, "bank<<16", v & 0xFFFF)
        return
    if c is not None and to_off(c[0]) is not None:
        add(c[1], to_off(c[0]), c[0], "rel" if mode in ("r", "rl") else "addr", anchor=label)
    elif mode in ABS_MODES:
        full = (prog.value(label) & 0xFF0000) | v
        add("abs-label", to_off(full), full, "addr", anchor=label)
    else:
        problems.append((off, "operand names a label but no ROM address follows from its bytes"))


def ent_text(prog, off):
    ent = prog.db.operands.get(canon(off))
    return ent[0] if ent is not None else ""


def symbolic_fields(prog, g):
    """-> (fields, problems, pinned, bank_starts): every value the generator wrote as an expression, and
    every operand it left as a number although the CPU's rules give it a ROM target."""
    fields, problems, pinned, starts = [], [], [], []
    neg = set(prog.neg_index)
    for off in prog.insn_offs:
        ins = prog.insn[off]
        if off in g.sym_sites:
            _operand_fields(prog, ins, fields, problems, pinned)
            continue
        c = cpu_target(prog, ins)
        t = to_off(c[0]) if c is not None else None
        if t is None and off < M.size and ins.op in (0x20, 0x4C) and 0x2000 <= ins.val < 0x8000 and not M.whole_bank(c[0] >> 16):
            problems.append((off, "%s $%04X goes to no ROM in bank $%02X, where db/modules.txt says this file runs (run=)" % (
                OPS[ins.op][0].lower(), ins.val, c[0] >> 16)))
        if t is None or t >= prog.n or (t >= M.size and off < M.size):
            continue
        mode = OPS[ins.op][1]
        if off in neg:
            continue                                    # lda $FFC8,x: X - $38, no address
        if mode in ("ax", "ay", "alx") and ((ins.val & 0xFFFF) < 0x10 or prog.is_displacement(ins)):
            starts.append(off)                          # lda $0000,y: the register holds the address
            continue
        if mode == "axi" and ins.val < 0x10 and not ins.x:
            starts.append(off)                          # jmp ($0000,x): the same; an operand that names a table is in sym_sites
            continue
        fields.append(Field(off, off + 1, ins.ln - 1, "number", t, c[0], "rel" if mode in ("r", "rl") else "addr"))
    banks, jumps = {}, {}
    for d in prog.datadefs:
        if d.args.get("_ents") is not None:
            b = prog.ptr_bank(d.args, d.args["_off"])
            for i in range(d.args["_off"], d.args["_end"], d.args["_size"]):
                banks[i] = ("ptr16" if d.args["_size"] == 2 else "ptr24", d.args["_size"], b)
    for o, tb in prog.table_at.items():
        for i in range(o, o + (tb.end - tb.start), tb.size):
            banks[i] = ("jumptable-1" if tb.minus1 else "jumptable", tb.size, tb.bank)
            at = to_off(tb.site) if tb.site is not None and tb.size == 2 else None
            if at in prog.insn and prog.insn[at].op in (0x6C, 0x7C, 0xFC, 0x60):    # not RTL, which takes the bank from the stack
                jumps[i] = at
    for off in sorted(g.sym_data):
        if off in banks:
            kind, n, bank = banks[off]
        elif off in prog.packed:
            v = int.from_bytes(prog.img[off:off + 3], "little")
            a = packed.address(v, prog.packed[off])
            if off in prog.field_ends:
                _n, t, a = prog.ptr_fields[off]
                fields.append(Field(off, off, 3, "packed24", t, a, (prog.packed[off], v), prog.field_ends[off]))
                continue
            fields.append(Field(off, off, 3, "packed24", to_off(a), a, (prog.packed[off], v)))
            continue
        elif off in prog.ptr_fields:
            n, t, a24 = prog.ptr_fields[off]
            kind, bank = "codec16" if n == 2 else "codec24", a24 >> 16
            if off in prog.field_ends:
                fields.append(Field(off, off, n, kind, t, a24, "addr", prog.field_ends[off]))
                continue
        else:
            problems.append((off, "symbolic data field of no known kind"))
            continue
        v = int.from_bytes(prog.img[off:off + n], "little")
        bias = 0
        if kind == "jumptable-1":
            v, bias = v & 0xFF0000 | (v + 1) & 0xFFFF, -1
        a = v if n == 3 else (bank << 16) | v
        t = to_off(a)
        if t is None and n == 3 and gameprofile.current().bank_without_base:
            t = to_off(M.with_base(a))                  # stored without the $C0 bits
        fields.append(Field(off, off, n, kind, t, a, "addr", bias, jump=jumps.get(off)))
        if off in g.bank_at:
            fields.append(Field(g.bank_at[off], g.bank_at[off], 1, "call-bank", t, a, "bank"))
    return fields, problems, pinned, starts


# ---------------------------------------------------------------------------------- the check
class Layout:
    """pieces [(original offset, original end, new run address)] as a map. plan: the changed codec ranges of a build that is also
    --mod (modbuild.ModPlan). They are in no piece; an original place in one has the address that a reference to it follows to."""

    def __init__(self, pieces, value, plan=None):
        self.plan = plan
        self.changed = sorted(plan.changed.values(), key=lambda a: a.o) if plan is not None else []
        self.at = {}                                    # start of a changed range -> its new address
        self.pieces = sorted(pieces)
        self.ends = [a.e for a in self.changed]
        if self.changed:
            cut = []
            for (a, b, cur) in self.pieces:
                at = a
                for c in self.changed:
                    if a <= c.o and c.e <= b:
                        self.at[c.o] = cur + c.o - a
                        if at < c.o:
                            cut.append((at, c.o, cur + at - a))
                        at = c.e
                if at < b:
                    cut.append((at, b, cur + at - a))
            self.pieces = cut
        self.starts = [t[0] for t in self.pieces]
        self.value = value                              # original offset -> original run address

    def whole(self):
        """The pieces for the shift map, sorted: an edited range is one of its own, from its start on, no longer than it is now. What
        lies behind the first changed byte of it may be at another distance from the start."""
        return sorted(self.pieces + [(c.o, c.o + min(c.e - c.o, len(c.new)), self.at[c.o]) for c in self.changed if c.o in self.at and len(c.new)])

    def find(self, off):
        i = bisect.bisect_right(self.starts, off) - 1
        return self.pieces[i] if i >= 0 and off < self.pieces[i][1] else None

    def new(self, off):
        """New run address of an original byte, or None."""
        c = self.edited(off)
        if c is not None:
            n = self.plan.new_offset(c, off)
            return None if n is None or c.o not in self.at else self.at[c.o] + n
        t = self.find(off)
        return t[2] + off - t[0] if t is not None else None

    def edited(self, off):
        """The changed codec range that holds an original byte, or None."""
        i = bisect.bisect_right(self.ends, off)
        return self.changed[i] if i < len(self.changed) and self.changed[i].o <= off else None

    def delta(self, off, site=None):
        """By how much the address of an original byte changes. site: where a pointer to it stands: one of the same codec, in a
        range that did not change, already counts in the new contents of a changed range."""
        c = self.edited(off) if site is not None else None
        if c is not None and self.plan.same_codec(c, site) is not None:
            off = c.o
        a = self.new(off)
        return None if a is None else a - self.value(off)

    def one_thing(self, target, anchor):
        """True when both are in the same changed range (or the target is its end): what is in it may have moved in it."""
        c = self.edited(anchor)
        return c is not None and target is not None and (c is self.edited(target) or target == c.e and c.o in self.at and
                                                         self.new(target) == self.at[c.o] + len(c.new))


class Result:
    def __init__(self):
        self.count = collections.Counter()              # same, relocated, moved, padding, dropped
        self.fail = collections.OrderedDict()           # reason -> [(original offset or None, text)]
        self.kinds = collections.defaultdict(collections.Counter)
        self.biased = []                                # [(site, text)]
        self.lone_banks = []                            # imm16 sites, see lone_banks()
        self.rows = []                                  # [(site, off, kind, target moved?, changed?)]
        self.pinned = []
        self.notes = []
        self.paired = set()                             # bank_pairs(), when files move to other banks
        self.far_pairs = self.far_own = 0

    def bad(self, reason, off, text):
        self.fail.setdefault(reason, []).append((off, text))

    @property
    def ok(self):
        return not self.fail


PAIR_SPAN = 24


def bank_pairs(fields, lay, together):
    """Offsets of the 16-bit immediates that have the bank byte of their address in an immediate at most
    PAIR_SPAN bytes away that names the same piece of the layout, or the same changed range: when that piece moves to another
    bank, the bank byte follows and the word is still right. `together`: offsets of words that have it among the same parameters."""
    banks = sorted((f.site, f.target) for f in fields if f.kind == "imm-bank" and f.target is not None)
    sites = [b[0] for b in banks]
    out = set(together)
    for f in fields:
        if f.kind not in ("imm16", "imm16-1") or f.target is None:
            continue
        for i in range(bisect.bisect_left(sites, f.site - PAIR_SPAN), bisect.bisect_right(sites, f.site + PAIR_SPAN)):
            if canon(banks[i][1]) >> 16 == canon(f.target) >> 16 and (
                    lay.delta(banks[i][1]) == lay.delta(f.target) or lay.edited(f.target) is lay.edited(banks[i][1]) is not None):
                out.add(f.off)
                break
    return out


def expected(f, lay, res=None):
    """The value field `f` must hold in the new layout: an int, or an error text."""
    target, addr, bias = f.target, f.addr, f.bias
    if f.anchor is not None and (target is None or lay.delta(target) != lay.delta(f.anchor)) and not lay.one_thing(target, f.anchor):
        a = views.like(addr, lay.value(f.anchor))
        k = ((addr & 0xFFFF) - (a & 0xFFFF)) if f.kind != "long" else addr - a
        if k >= 0:
            return "the address lies in another piece of the layout than the label the operand names"
        # a base below its table (the index starts at a higher number): it belongs to the label
        target, addr, bias = f.anchor, addr - k, k
        if res is not None:
            res.biased.append((f.site, "base %d byte(s) below the label at %s" % (-k, fa(a))))
    if target is None:
        return "the original value names no byte of the image"
    if bias > 0 and f.kind in ("codec16", "codec24", "packed24"):   # the end of the thing: of a changed range in its new length
        c = lay.edited(target)
        if c is not None and c.o == target and c.e == target + bias:
            bias = len(c.new)
    d = lay.delta(target, f.site)
    if d is None:
        return "its target %s is not in the new layout" % fa(addr)
    mask = (1 << (8 * f.n)) - 1
    new = addr + d
    if views.is_low(addr):                              # 32 KB pieces: a step over the end of one is a step of $10000 too
        new = views.low_view(canon(to_off(addr)) + d)
    if f.kind == "packed24":
        v = packed.value(new + bias, *f.part)
        return "its target moved to %s, which a pointer with %s cannot name" % (fa(new), packed.describe(f.part[0])) if v is None else v
    if f.part == "rel":
        pc = lay.new(f.site)
        if pc is None or (pc >> 16) != (new >> 16):
            return "branch and target are in different banks"
        disp = (new & 0xFFFF) - ((pc & 0xFFFF) + 1 + f.n)
        lim = 1 << (8 * f.n - 1)
        if f.n == 1 and not -lim <= disp < lim:
            return "branch target out of reach"
        return disp & mask
    own = f.jump is not None and lay.value(f.jump) >> 16 == addr >> 16      # reached in the program bank of the jump
    if own and lay.new(f.jump) is not None and lay.new(f.jump) >> 16 != new >> 16:
        return "the jump at %s runs in bank $%02X now, and its target is in bank $%02X" % (fa(canon(f.jump)), lay.new(f.jump) >> 16, new >> 16)
    if f.part == "addr" and f.n == 2 and (new >> 16) != (addr >> 16) and not own:
        if res is not None and f.off in res.paired:
            res.far_pairs += 1
            return (new + bias) & mask
        if not views.is_low(addr) and lay.delta(f.off) == d and canon(f.off) >> 16 == canon(target) >> 16:
            if res is not None:
                res.far_own += 1
            return (new + bias) & mask                  # the pointer moved to that bank too
        return "its target moved to another bank, which 16 bits cannot say"
    if f.part == "addr" and f.n == 2 and (new & 0xFFFF) < 0x8000 <= (addr & 0xFFFF):
        at = lay.value(f.off)
        if not M.whole_bank(at >> 16) and (f.kind == "jump16" or at >> 16 == 0 and at >= 0xFFE0):
            return "the jump or vector is used in bank $%02X, which shows only the upper half of its target's bank" % (at >> 16)
    return (PARTS[f.part](new) + bias) & mask


def check_image(img, lay, fields, read, lo, hi, res):
    """Hold the bytes lo..hi of the original image to the rules `bytes` and `fields`. `read(run
    address, n)` gives bytes of the build, or None outside it."""
    inside = [f for f in fields if lo <= f.off < hi and lay.edited(f.off) is None]
    covered = {}
    for f in inside:
        for i in range(f.off, f.off + f.n):
            if i in covered:
                res.bad("field overlap", f.site, "two fields share the byte at %s" % fa(canon(i)))
            covered[i] = f
    for (a, b, cur) in lay.pieces:
        if not lo <= a < hi:
            continue
        new = read(cur, b - a)
        if new is None or len(new) != b - a:
            res.count["unmapped"] += b - a
            res.bad("unmapped", a, "%d byte(s) from here are placed at %s, outside the ROM" % (b - a, fa(cur)))
            continue
        if cur != lay.value(a):
            res.count["moved"] += b - a
        old = img[a:b]
        if new == old:
            res.count["same"] += b - a
            continue
        for i in range(b - a):
            if new[i] == old[i]:
                res.count["same"] += 1
            elif a + i in covered and covered[a + i].kind not in (CONST, "number"):
                res.count["relocated"] += 1
            else:
                res.count["unexpected"] += 1
                res.bad("unexplained change", a + i, "$%02X -> $%02X outside every symbolic field" % (old[i], new[i]))
    for f in inside:
        old = int.from_bytes(img[f.off:f.off + f.n], "little")
        at = lay.new(f.off)
        raw = read(at, f.n) if at is not None else None
        if raw is None:
            res.bad("unmapped", f.site, "a field of kind %s is not in the new ROM" % f.kind)
            continue
        new = int.from_bytes(raw, "little")
        c = res.kinds[f.kind]
        c["fields"] += 1
        if f.kind == CONST:
            if new != old:
                res.bad("wrong value", f.site, "a constant changed: $%X -> $%X" % (old, new))
            continue
        want = expected(f, lay, res)
        if isinstance(want, str):
            res.bad("cannot be checked", f.site, "%s ($%X): %s" % (f.kind, old, want))
            continue
        base = f.target if f.target is not None else f.anchor
        moved = bool(lay.delta(base))
        c["target moved"] += moved
        c["changed"] += new != old
        if f.kind != "number":
            res.rows.append((f.site, f.off, f.kind, moved, new != old))
        if new != want:
            res.bad("wrong value", f.site, "%s: original $%X, built $%X, the moved target needs $%X" % (
                f.kind, old, new, want))


def check_changed(prog, lay, fields, read, lo, hi, res, skip=()):
    """The changed codec ranges in lo..hi: their bytes are those the codec built, but for its pointers, and each of these holds
    the new address of the place it named. skip: starts of ranges with a check of their own."""
    known = {f.off: f for f in fields}
    for c in lay.changed:
        if not lo <= c.o < hi or c.o in skip:
            continue
        at = lay.at.get(c.o)
        got = read(at, len(c.new)) if at is not None else None
        if got is None or len(got) != len(c.new):
            res.bad("unmapped", c.o, "the changed range %s is not whole in the new ROM" % c.name)
            continue
        res.count["changed"] += 1
        res.count["edited"] += len(got)
        if at != lay.value(c.o):
            res.count["moved"] += len(got)
        want = bytearray(c.new)
        for (pos, x, kind, val) in c.fields:
            if kind == "raw":
                continue
            n = val[0] if kind == "told" else prog.ptr_fields[x][0]
            old = int.from_bytes(c.new[pos:pos + n], "little")
            if kind == "ext":                           # as in the original, and so is what it names
                f = known.get(x)
                if f is None:
                    continue
                t, v = f.target, expected(f, lay, res)
            else:
                form = val[1] if kind == "told" else prog.packed.get(x)
                named, place = val[2:] if kind == "told" else (val[2], val[:2]) if kind == "tgt" else (val[1], None)
                t = place[0] if place else val[0] if kind == "sym" else to_off(named)
                if t is None:
                    t = to_off(M.with_base(named))
                v = edited_value(n, form, old, named, lay.delta(t, x if kind == "sym" else None), lay.delta(c.o))
            k = res.kinds["edited"]
            k["fields"] += 1
            k["target moved"] += bool(t is not None and lay.delta(t))
            k["changed"] += got[pos:pos + n] != c.new[pos:pos + n]
            if isinstance(v, str):
                res.bad("cannot be checked", c.o, "the pointer at +$%X of %s ($%X): %s" % (pos, c.name, old, v))
                v = old
            want[pos:pos + n] = v.to_bytes(n, "little")
            if got[pos:pos + n] != want[pos:pos + n]:
                res.bad("wrong value", c.o, "the pointer at +$%X of %s: the codec has $%X, built $%X, the moved target needs $%X" % (
                    pos, c.name, old, int.from_bytes(got[pos:pos + n], "little"), v))
                want[pos:pos + n] = got[pos:pos + n]
        for i in range(len(got)):
            if got[i] != want[i]:
                res.bad("unexplained change", c.o, "+$%X of %s: the codec has $%02X, built $%02X, outside every pointer" % (i, c.name, want[i], got[i]))


def edited_value(n, form, old, addr, d, own):
    """What a pointer of a changed range must hold: it named addr, which moves by d; the range moves by `own`. -> int, or an error text."""
    if d is None:
        return "its target %s is not in the new layout" % fa(addr)
    new = addr + d
    if form is not None:
        v = packed.value(new, form, old)
        return "its target moved to %s, which a pointer with %s cannot name" % (fa(new), packed.describe(form)) if v is None else v
    if n == 2 and new >> 16 != addr >> 16 and d != own:
        return "its target moved to another bank, which 16 bits cannot say"
    return new & (1 << 8 * n) - 1


def check_accounting(img, lay, areas, built, res, free=()):
    """Every original ROM byte is placed or left-out filler (runs of $00 or $FF: what a shrunk run gave up
    and the free end of a bank can lie side by side); the pieces do not overlap; what no piece
    covers in the new ROM is filler. areas: [(file offset, size, filler byte)]. free: [(start, end)] of what the
    `filler` lines name, which may hold any bytes."""
    pos = 0
    new = []
    for c in lay.changed:
        if c.o < M.size and c.o in lay.at:
            fo = file_off(lay.at[c.o])
            if fo is not None:
                new.append((fo, fo + len(c.new), c.o))
    for (a, b, cur) in sorted([t for t in lay.pieces if t[0] < M.size] + [(c.o, c.e, None) for c in lay.changed if c.o < M.size],
                              key=lambda t: t[0]) + [(M.size, M.size, None)]:
        if a < pos:
            res.bad("overlap", a, "original bytes placed twice")
        if a > pos:
            res.count["dropped"] += a - pos
            left = bytearray(img[pos:a])
            for (o, e) in free:
                if o < a and e > pos:
                    left[max(o, pos) - pos:min(e, a) - pos] = bytes([0xFF]) * (min(e, a) - max(o, pos))
            runs = [(b, len(list(g))) for (b, g) in itertools.groupby(left)]
            if not all(b in (0x00, 0xFF) and (n >= 8 or len(runs) == 1) for (b, n) in runs):
                res.bad("unmapped", pos, "%d original byte(s) that are not filler are in no piece" % (a - pos))
        pos = max(pos, b)
        if cur is not None:
            fo = file_off(cur)
            if fo is not None:
                new.append((fo, fo + b - a, a))
    new.sort()
    pos = 0
    holes = []
    out = _out or M
    for (a, b, o) in new + [(out.size, out.size, None)]:
        if a < pos:
            res.bad("overlap", o, "two pieces share bytes of the new ROM at %s" % fa(out.canon(a)))
        if a > pos:
            holes.append((pos, a))
        pos = max(pos, b)
    for (a, b) in holes:
        res.count["padding"] += b - a
        for i in range(a, b):
            if built[i] != 0xFF and not any(s <= i < s + n and built[i] == fill for (s, n, fill) in areas):
                res.bad("unexplained change", None, "new ROM %s: $%02X where the layout has only filler" % (
                    fa(out.canon(i)), built[i]))
                break


def check_stream(slot, want, res, where, packing):
    """A packed program: unpacked it must give `want`, and what is left of its slot must be filler."""
    try:
        data, used = packing.unpack(slot, 0)
    except (ValueError, IndexError) as e:
        res.bad("compressed program", where, "the blob does not decode: %s" % e)
        return
    if used > len(slot):
        res.bad("compressed program", where, "the stream runs past its slot")
    elif data != want:
        i = next((i for i in range(min(len(data), len(want))) if data[i] != want[i]), min(len(data), len(want)))
        res.bad("compressed program", where, "decodes to %d bytes, the linked image has %d; first difference at +$%X" % (
            len(data), len(want), i))
    elif set(slot[used:]) - {packing.fill}:
        res.bad("compressed program", where, "bytes other than $%02X after the end of the stream" % packing.fill)
    else:
        res.notes.append("the blob at %s (%d of %d bytes) decodes to the linked image, %d bytes" % (
            fa(canon(where)), used, len(slot), len(want)))


def verify(prog, g, built, overlays=(), labels=None):
    """Check a shifted build. overlays: [(blob start offset, blob end offset, overlay start and end offset
    in the image, linked bytes, packing (overlays.py))]; labels: the linker's label file {name: address}. -> Result"""
    res = Result()
    fields, problems, res.pinned, res.bank_starts = symbolic_fields(prog, g)
    for (o, t) in problems:
        res.bad("cannot be checked", o, t)
    res.lone_banks = lone_banks(prog, fields)
    lay = Layout(g.pieces, prog.value, getattr(g, "mod", None))
    if getattr(g, "moves", None):
        res.paired = bank_pairs(fields, lay, g.bank_at)
    global _out
    _out = getattr(g, "out", None)
    size = (_out or M).size
    if len(built) != size:
        res.bad("unmapped", None, "the build has %d bytes" % len(built))
        return res

    def rom(addr, n):
        fo = file_off(addr)
        return built[fo:fo + n] if fo is not None and fo + n <= size else None

    img = bytes(prog.img)
    check_accounting(img, lay, [(file_off(a[1]), a[2], a[4]) for a in getattr(g, "all_areas", g.areas) if a[3] == "rom"], built, res, g._filler_ranges())

    # a blob with a verifier: its bytes are explained by the image it decodes to, nothing else is
    masked = bytearray(img)
    for (bs, be, vo, ve, linked, packing) in overlays:
        grown = lay.edited(bs)
        slot = b"".join(rom(cur + max(a, bs) - a, min(b, be) - max(a, bs)) or b""
                        for (a, b, cur) in lay.pieces if a < be and b > bs) if grown is None else rom(lay.at.get(bs, -1), len(grown.new)) or b""
        if len(slot) != (be - bs if grown is None else len(grown.new)):
            res.bad("unmapped", bs, "the compressed program is not whole in the new ROM")
            continue
        res.count["blob bytes changed"] += sum(a != b for a, b in zip(slot, img[bs:be])) + abs(len(slot) - (be - bs))
        if grown is None:
            masked[bs:be] = slot
        check_stream(slot, contents(packing, linked), res, bs, packing)
    check_image(bytes(masked), lay, fields, rom, 0, M.size, res)
    check_changed(prog, lay, fields, rom, 0, M.size, res, {o[0] for o in overlays})
    programs = {o[2]: o for o in overlays}              # one of the copies of its packed bytes stands for all
    for (bs, be, vo, ve, linked, packing) in programs.values():
        base = prog.value(vo)

        def ram(addr, n):
            return linked[addr - base:addr - base + n] if addr >= base else None
        check_image(img, lay, fields, ram, vo, ve, res)
        check_changed(prog, lay, fields, ram, vo, ve, res)
        length = ve - vo + sum(c.delta for c in lay.changed if vo <= c.o < ve)
        if len(linked) != length:
            res.bad("compressed program", bs, "the linked image has %d bytes, not %d" % (len(linked), length))
    if M.size + sum(x[3] - x[2] for x in programs.values()) != prog.n:
        res.bad("compressed program", None, "the image of a program that runs from RAM was not checked: the lines `packed program` below say what is missing")
    if labels is not None:
        for name, lab in prog.label_by_name.items():
            if name in labels:
                res.count["labels"] += 1
                if labels[name] != lay.new(lab.off):
                    res.bad("label", lab.off, "%s is linked at %s, the layout map has it at %s" % (
                        name, fa(labels[name]), fa(lay.new(lab.off)) if lay.new(lab.off) is not None else "none"))
    return res


def raw_banks(prog, g):
    """Instructions that load, as a plain number, the bank that a moved file left: perhaps the bank byte
    of a pointer to it, which then still names the old bank.
    Only the bank itself is looked for, not its number in a mirror or its place in a table. -> [(offset, bank)]"""
    left = {b for r in prog.regions if r.path in g.moves for b in (r.start >> 16, r.run)}
    return [(o, prog.insn[o].val) for o in prog.insn_offs
            if prog.insn[o].op in (0xA9, 0xA2, 0xA0) and prog.insn[o].val in left
            and o not in g.sym_sites]


def stayed_behind(prog, g):
    """Operands in a moved file that reach data in a file that stayed, or came to another bank, where the code says that the data
    bank is the bank it runs in: `PHK : PLB` gives the new one now. -> [(offset, address)]"""
    out = []
    lay = Layout(g.pieces, prog.value, getattr(g, "mod", None))
    for r in prog.regions:
        if r.path in g.moves:
            i = bisect.bisect_left(prog.insn_offs, r.off)
            while i < len(prog.insn_offs) and prog.insn_offs[i] < r.offend:
                o = prog.insn_offs[i]
                i += 1
                c = cpu_target(prog, prog.insn[o])
                t = to_off(c[0]) if c is not None and c[1] == "abs" else None
                if t is not None and t < M.size and c[0] >> 16 == r.run and o in g.sym_sites and lay.new(t) is not None and \
                        lay.new(t) >> 16 != lay.new(o) >> 16:
                    out.append((o, c[0]))
    return out


def far_references(prog, g):
    """For a modified build with files moved to other banks: the 16-bit references that cannot follow.
    -> [(original offset, text)]"""
    fields, _problems, _pinned, _banks = symbolic_fields(prog, g)
    lay = Layout(g.pieces, prog.value)
    res = Result()
    res.paired = bank_pairs(fields, lay, g.bank_at)
    out = []
    for f in fields:
        if f.part == "addr" and f.n == 2 and f.kind != CONST:
            want = expected(f, lay, res)
            if isinstance(want, str):
                out.append((f.off, "%s (%s): %s" % (f.kind, fa(f.addr), want)))
    return out


def report_lines(res, describe=None, limit=12):
    """Text lines for the build's report."""
    describe = describe or (lambda o: fa(canon(o)))
    c = res.count
    lines = ["bytes moved: %d; compared through the layout map: %d unchanged, %d relocated, %d unexpected, "
             "%d unmapped; %d byte(s) of padding, %d of filler left out" % (
                 c["moved"], c["same"], c["relocated"], c["unexpected"], c["unmapped"], c["padding"], c["dropped"])]
    if c["changed"]:
        lines.append("  %d changed codec range(s), %d byte(s) as the codec built them but for their pointers (`edited` below)" % (c["changed"], c["edited"]))
    for n in res.notes:
        lines.append("  %s (%d byte(s) of the blob differ from the original)" % (n, c["blob bytes changed"]))
    if c["labels"]:
        lines.append("  %d labels of the linker's label file compared with the layout map" % c["labels"])
    lines.append("symbolic fields, each checked against its moved target (fields / target moved / value changed; "
                 "bank of the target from):")
    tot = collections.Counter()
    for k, (what, bank) in KINDS.items():
        if k in res.kinds:
            v = res.kinds[k]
            tot.update(v)
            lines.append("  %-10s %6d %6d %6d  %s; %s" % (
                k, v["fields"], v["target moved"], v["changed"], what, bank))
    lines.append("  %-10s %6d %6d %6d" % ("total", tot["fields"], tot["target moved"], tot["changed"]))
    lines.append("  plus %d symbolic operands with no ROM address (RAM, registers, record offsets, constants): unchanged" %
                 res.kinds[CONST]["fields"])
    lines.append("not proved by the bytes alone:")
    dbk = sum(res.kinds[k]["fields"] for k, v in KINDS.items() if v[1] == "database" and k in res.kinds)
    lines.append("  %d field(s) whose bank the database names (kinds marked `database`)" % dbk)
    lines.append("  %d of the 16-bit immediates have neither the program bank nor a bank immediate near by to "
                 "confirm it (listed below as `imm16-bank`)" % len(res.lone_banks))
    if res.far_own:
        lines.append("  %d 16-bit pointer(s) moved to another bank together with what they name (their reader must take "
                     "the bank from a reference that follows)" % res.far_own)
    if res.far_pairs:
        lines.append("  %d 16-bit immediate(s) name something that moved to another bank; the bank byte next to them "
                     "names the same thing" % res.far_pairs)
    for title, lst in (("base(s) below their table, checked against the label the database names", res.biased),
                       ("operand(s) pinned by a constant, not moved", res.pinned)):
        lines.append("  %d %s" % (len(lst), title))
        for (o, t) in lst:
            lines.append("    %s: %s" % (describe(o), t))
    lines.append("  %d bank-start operand(s) left as numbers ($0000,x: the register holds the address)" % len(res.bank_starts))
    for reason, lst in res.fail.items():
        lines.append("NOT PROVED, %s: %d" % (reason, len(lst)))
        for (o, t) in lst[:limit]:
            lines.append("    %s: %s" % (describe(o) if o is not None else "-", t))
        if len(lst) > limit:
            lines.append("    ... %d more" % (len(lst) - limit))
    return lines


# ---------------------------------------------------------------------------------- coverage
def write_fields(path, res):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# instruction or data item\tfield\tkind\ttarget moved\tvalue changed\n")
        for (site, off, kind, moved, changed) in sorted(res.rows):
            f.write("%s\t%s\t%s\t%d\t%d\n" % (fa(canon(site)), fa(canon(off)), kind, moved, changed))


def coverage(dirs):
    """-> (kinds, {field: [kind, target moved in any, changed in any, [changed per build]]})."""
    out = {}
    for i, d in enumerate(dirs):
        with open(os.path.join(d, "shift-fields.tsv"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("#"):
                    continue
                _site, off, kind, moved, changed = line.rstrip("\n").split("\t")
                r = out.setdefault(off, [kind, False, False, [False] * len(dirs)])
                r[1] |= moved == "1"
                r[2] |= changed == "1"
                r[3][i] = changed == "1"
    return out


def coverage_main(argv, lst=None):
    cov = coverage(argv)
    print("%-10s %7s  %s  %7s  %-22s %s" % ("kind", "fields", "  ".join("%7s" % os.path.basename(
        os.path.normpath(d))[-7:] for d in argv), "any", "never: target moved", "never: target did not move"))
    tot = [0] * (4 + len(argv))
    for k in KINDS:
        rows = [r for r in cov.values() if r[0] == k]
        if not rows:
            continue
        v = [len(rows)] + [sum(r[3][i] for r in rows) for i in range(len(argv))] + [
            sum(r[2] for r in rows), sum(r[1] and not r[2] for r in rows), sum(not r[1] and not r[2] for r in rows)]
        tot = [a + b for a, b in zip(tot, v)]
        print("%-10s %7d  %s  %7d  %-22d %d" % (k, v[0], "  ".join("%7d" % x for x in v[1:-3]), v[-3], v[-2], v[-1]))
    v = tot
    print("%-10s %7d  %s  %7d  %-22d %d" % ("total", v[0], "  ".join("%7d" % x for x in v[1:-3]), v[-3], v[-2], v[-1]))
    if lst:
        with open(lst, "w", encoding="utf-8", newline="\n") as f:
            f.write("# fields whose value no listed build changed: field, kind, did its target move in any\n")
            for off, r in sorted(cov.items()):
                if not r[2]:
                    f.write("%s\t%s\t%s\n" % (off, r[0], "moved" if r[1] else "not moved"))
    return 0


ADDR_IMM_OPS = frozenset((0xA9, 0xA2, 0xA0, 0xC9, 0xE0, 0xC0, 0x69, 0xE9))  # LDA LDX LDY CMP CPX CPY ADC SBC

def _near_banks(prog, off, span=48):
    """ROM bank immediates (LDA/LDX/LDY #$BB, 8- or 16-bit) within `span` bytes of off, same region."""
    reg = prog.region_of(off)
    banks = []
    for o in range(off - span, off + span):
        ins = prog.insn.get(o)
        if ins is None or prog.region_of(o) is not reg or ins.op not in (0xA9, 0xA2, 0xA0):
            continue
        v = ins.val if ins.ln == 2 else (ins.val if ins.val < 0x100 else None)
        if v is not None and (v in M.canon_banks or M.mode == "lorom" and M.canon_bank(v) is not None) and v not in banks:
            banks.append(v)
    return banks


def lone_banks(prog, fields):
    """The 16-bit address immediates whose bank, as the database has it, is neither the bank the code
    runs in nor a bank immediate near by: nothing in the code next to them confirms it."""
    out = []
    for f in fields:
        if f.kind in ("imm16", "imm16-1"):
            b = f.addr >> 16
            if b != prog.run_bank(f.site) and (M.canon_bank(b) is None or
                                                 M.canon_bank(b) not in _near_banks(prog, f.site)):
                out.append(f.site)
    return out


def raw_scan(prog, g):
    """-> {class: [(offset, text)]} of operands / data words that look like ROM addresses."""
    out = collections.defaultdict(list)
    labels = prog.labels
    routines = set(prog.routines)
    neg = set(prog.neg_index)
    for off in prog.insn_offs:
        ins = prog.insn[off]
        mn, mode = OPS[ins.op]
        if off in g.sym_sites or mode in ("imp", "acc", "r", "sr", "sry"):
            continue
        txt = None
        P = ins.val
        if ins.op in (0x20, 0x4C, 0x22, 0x5C, 0x82, 0xFC, 0x7C):
            if mode == "rl" or (ins.op in (0x20, 0x4C) and prog.region_of(off).run >= 0):
                pass
            if mode == "axi" and P < 0x10 and not ins.x:        # `jmp ($0000,x)`: X is the address
                continue
            if ins.op in (0x20, 0x4C, 0xFC, 0x7C):
                o = to_off((prog.run_bank(off) << 16) | P)
                if o is not None and o < prog.n:
                    out["ctl"].append((off, "%s $%04X" % (mn, P)))
            elif ins.op in (0x22, 0x5C):
                o = to_off(P)
                if o is not None and o < prog.n:
                    out["ctl"].append((off, "%s $%06X" % (mn, P)))
            continue
        if mode == "rl":
            if ins.op == 0x62:
                out["ctl"].append((off, "PER"))
            continue
        if mode in LONG_MODES:
            if to_off(P) is not None and (P >> 16) not in (0x7E, 0x7F) and ((P >> 16) >= 0x40 or (P & 0xFFFF) >= 0x8000):
                out["long-rom"].append((off, "%s $%06X" % (mn, P)))
            continue
        if mode in ABS_MODES or mode in ("ai", "axi", "ail"):
            if ins.op == 0xF4:
                o = to_off((prog.run_bank(off) << 16) | ((P + 1) & 0xFFFF))
                if o is not None and o in prog.insn and (o in routines or o in labels):
                    out["imm-code"].append((off, "PEA $%04X (return address -1?)" % P))
                elif o is not None and o in labels:
                    out["imm-data"].append((off, "PEA $%04X" % P))
                continue
            if off in neg:
                out["neg-index"].append((off, "%s $%04X (-$%X)" % (mn, P, 0x10000 - P)))
                continue
            db = prog.ctx["DB"].get(off)
            if db is None or db[0] != "const":
                if P >= 0x8000:
                    out["abs-rom?"].append((off, "%s $%04X (DB unknown)" % (mn, P)))
                elif (0x4400 <= P < 0x8000 or 0x2000 <= P < 0x2100) and any(
                        to_off(b << 16 | P) is not None for b in M.canon_banks):       # LoROM: never ROM
                    out["abs-noctx"].append((off, "%s $%04X (DB unknown)" % (mn, P)))
            continue
        if mode in ("im", "ix") and ins.ln == 3 and ins.op in ADDR_IMM_OPS:
            if P < 0x0100:
                continue
            o = to_off((prog.run_bank(off) << 16) | P)
            if o is not None and o < prog.n and o in labels:
                lab = labels[o]
                if prog.kind[o] == 1:
                    out["imm-code"].append((off, "%s #$%04X = %s" % (mn, P, lab.name)))
                else:
                    out["imm-data"].append((off, "%s #$%04X = %s" % (mn, P, lab.name)))
                continue
            for bk in _near_banks(prog, off):
                if bk == prog.run_bank(off):
                    continue
                o = to_off((bk << 16) | P)
                if o is not None and o < prog.n and o in labels and prog.kind[o] != 1:
                    out["imm-data"].append((off, "%s #$%04X = %s (bank immediate $%02X nearby)" % (
                        mn, P, labels[o].name, bk)))
                    break
            continue
        if mode in ("im", "i8") and ins.ln == 2 and ins.op == 0xA9 and M.is_rom_bank(P):
            nxt = prog.insn.get(off + 2)
            if nxt is not None and OPS[nxt.op][0] in ("PHA", "STA"):
                out["imm-bank"].append((off, "LDA #$%02X then %s" % (P, OPS[nxt.op][0])))
            continue
        if mode == "bm":
            src = P >> 8
            if M.is_rom_bank(src) or (src < 0x40 and src not in (0x7E, 0x7F)):
                out["mvn-rom"].append((off, "%s src bank $%02X" % (mn, src)))
    # data words in untyped ROM slices outside codec ranges: equal to a routine start in the bank
    for name, (o0, ln) in g.slices.items():
        if o0 >= M.size:
            continue
        bank = prog.run_bank(o0) if prog.region_of(o0) else M.bank_of(o0)
        for o in range(o0, o0 + ln - 1):
            v = prog.img[o] | (prog.img[o + 1] << 8)
            if v < 0x8000 and not M.whole_bank(bank):
                continue
            t = to_off((bank << 16) | v)
            if t is not None and t in routines and labels.get(t) is not None:
                out["data-ptr"].append((o, "$%04X = %s" % (v, labels[t].name)))
    return out


def main(argv=None):
    ap = cli.parser(__doc__)
    sub = ap.add_subparsers(dest="command", required=True, metavar="COMMAND")
    sub.add_parser("selftest", help="synthetic cases, no ROM needed")
    p = sub.add_parser("coverage", help="fields that changed value in no build")
    p.add_argument("dirs", nargs="+", metavar="DIR", help="folder of a moved build, with its shift-fields.tsv")
    p.add_argument("--list", metavar="FILE", help="write the fields no build changed")
    args = ap.parse_args(argv)
    if args.command == "selftest":
        from snesdis.build import shiftcheck_test
        return shiftcheck_test.main()
    return coverage_main(args.dirs, args.list)
